"""Prepare host bind mounts and validate them when the container starts."""

import argparse
import ipaddress
import json
import os
import posixpath
import re
import stat
import sys
import subprocess
from pathlib import Path
from urllib.parse import quote


def load_mounts(crates_root: Path) -> list[tuple[str, str]]:
    config_path = crates_root / "buildcrate_config.json"
    if not config_path.exists():
        config_path.write_text('{\n  "mounts": []\n}\n', encoding="utf-8")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read {config_path}: {exc}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("mounts", []), list):
        raise ValueError(f"{config_path}: expected an object with a mounts array")

    result = []
    names = set()
    for index, mount in enumerate(config.get("mounts", [])):
        if isinstance(mount, str):
            host, name = mount, None
        elif isinstance(mount, dict):
            host = mount.get("host") or mount.get("path")
            name = mount.get("name")
        else:
            raise ValueError(f"{config_path}: mounts[{index}] must be a string or object")
        if not isinstance(host, str) or not host:
            raise ValueError(f"{config_path}: mounts[{index}] has no host directory")
        if name is not None and not isinstance(name, str):
            raise ValueError(f"{config_path}: mounts[{index}] name must be a string")
        name = name or Path(host).name or f"mount-{index + 1}"
        name = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip(".-")
        name = name or f"mount-{index + 1}"
        if name in names:
            raise ValueError(f"{config_path}: duplicate source mount name {name!r}")
        names.add(name)
        result.append((host, name))
    return result


def host_mounts(crates_root: Path) -> list[tuple[Path, str]]:
    crates_root = crates_root.expanduser().resolve()
    if not crates_root.is_dir():
        raise ValueError(f"Storage directory does not exist: {crates_root}")
    result = [(crates_root.resolve(), "/crates")]
    for host, name in load_mounts(crates_root):
        path = Path(host).expanduser()
        if not path.is_absolute():
            path = crates_root / path
        path = path.resolve()
        if not path.is_dir():
            raise ValueError(f"Configured source mount does not exist: {path}")
        result.append((path, f"/source/{name}"))
    return result


def environment_values(values: list[str]) -> dict[str, str]:
    result = {}
    for value in values:
        name, separator, supplied = value.partition("=")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Invalid environment variable name: {name!r}")
        if not separator:
            if name not in os.environ:
                raise ValueError(f"Host environment variable {name!r} is not set")
            supplied = os.environ[name]
        if "\0" in supplied:
            raise ValueError(f"Environment variable {name!r} contains a NUL byte")
        result[name] = supplied
    return result


def display_mounts(x11: bool, wayland: bool) -> tuple[list[tuple[Path, str]], dict[str, str]]:
    mounts: list[tuple[Path, str]] = []
    environment: dict[str, str] = {}
    if x11:
        socket_dir = Path("/tmp/.X11-unix")
        if not socket_dir.is_dir():
            raise ValueError("X11 socket directory /tmp/.X11-unix does not exist")
        if not os.environ.get("DISPLAY"):
            raise ValueError("DISPLAY must be set on the host for X11")
        mounts.append((socket_dir, str(socket_dir)))
        environment["DISPLAY"] = os.environ["DISPLAY"]
        configured_authority = os.environ.get("XAUTHORITY")
        authority = Path(configured_authority or Path.home() / ".Xauthority")
        if configured_authority and not authority.is_file():
            raise ValueError(f"XAUTHORITY is not a file: {authority}")
        if authority.is_file():
            authority = authority.resolve()
            mounts.append((authority, f"{authority}:ro"))
            environment["XAUTHORITY"] = str(authority)
    if wayland:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        display = os.environ.get("WAYLAND_DISPLAY", "")
        if not runtime or not Path(runtime).is_absolute() or not Path(runtime).is_dir():
            raise ValueError("XDG_RUNTIME_DIR must be an existing absolute directory for Wayland")
        socket_path = Path(runtime) / display
        if not display or "/" in display or not socket_path.exists() or not stat.S_ISSOCK(socket_path.stat().st_mode):
            raise ValueError("WAYLAND_DISPLAY must name an existing socket in XDG_RUNTIME_DIR")
        mounts.append((Path(runtime), runtime))
        environment.update(XDG_RUNTIME_DIR=runtime, WAYLAND_DISPLAY=display)
    return mounts, environment


def published_port(bind: str, host_port: int, container_port: int) -> str:
    address = ipaddress.ip_address(bind)
    if not 1 <= host_port <= 65535:
        raise ValueError(f"Invalid host port: {host_port}")
    host = f"[{address}]" if address.version == 6 else str(address)
    return f"{host}:{host_port}:{container_port}"


def compose_config(crates_root: Path, repo_root: Path) -> None:
    mounts = host_mounts(crates_root)
    mounts.append((repo_root.expanduser().resolve(), "/workspaces/buildcrate"))
    config = {
        "services": {
            "buildcrate": {
                "image": "buildcrate-slim",
                "build": {
                    "context": "..",
                    "dockerfile": "docker/Dockerfile_slim",
                },
                "volumes": [
                    {"type": "bind", "source": str(source).replace("$", "$$"), "target": target}
                    for source, target in mounts
                ],
            }
        }
    }
    path = repo_root / ".devcontainer" / "buildcrate.compose.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def mount_points() -> set[Path]:
    mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    points = set()
    for line in mountinfo.splitlines():
        encoded = line.split()[4]
        decoded = re.sub(
            r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), encoded
        )
        points.add(Path(decoded))
    return points


def verify_mounts(crates_root: Path, source_root: Path) -> None:
    points = mount_points()
    crates_root = crates_root.expanduser().resolve()
    source_root = source_root.expanduser().resolve()
    if crates_root not in points:
        raise ValueError(f"Storage directory is not mounted: {crates_root}")
    for _, name in load_mounts(crates_root):
        target = source_root / name
        if target.resolve() not in points:
            raise ValueError(
                f"Configured source directory is not mounted: {target}. "
                "Recreate the container using the Buildcrate launcher or devcontainer."
            )


def attached_container_uri(
    container_name: str,
    workspace_folder: str = "/projects",
) -> str:
    container_name = container_name.lstrip("/")
    if not container_name:
        raise ValueError("Container name or ID is required")
    if not workspace_folder.startswith("/"):
        raise ValueError("Workspace folder must be an absolute container path")
    workspace_folder = posixpath.normpath(workspace_folder)
    if workspace_folder == ".":
        raise ValueError("Workspace folder must be an absolute container path")
    config = json.dumps(
        {"containerName": f"{container_name}", "settings": {}, "cwd": workspace_folder},
        separators=(",", ":"),
    )
    authority = config.encode("utf-8").hex()
    #return f"vscode-remote://attached-container+{authority}{quote(workspace_folder, safe='/')}"
    # The above line just doesn't work. Going for something simpler
    return f"vscode-remote://attached-container+{container_name.encode('utf-8').hex()}{workspace_folder}"

def attach_container(
    container_name: str,
    workspace_folder: str | None = None,
    *,
    reuse_window: bool = False,
    code_command: str = "code",
    environment: dict[str, str] | None = None,
) -> None:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.Name}}\t{{.State.Running}}", container_name],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise ValueError(
            f"Could not inspect container {container_name!r}"
            + (f": {detail}" if detail else "")
        )
    resolved_name, separator, running = result.stdout.strip().partition("\t")
    if not separator or not resolved_name or running.lower() not in ("true", "false"):
        raise ValueError(f"Unexpected Docker inspection output for {container_name!r}")
    if running.lower() != "true":
        raise ValueError(f"Container {container_name!r} is not running")

    if environment is not None:
        script = """
import json
import os
import tempfile

values = json.load(__import__("sys").stdin)
directory = "/projects"
fd, temporary = tempfile.mkstemp(prefix=".buildcrate-env-", dir=directory)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(values, file)
    os.replace(temporary, os.path.join(directory, ".buildcrate-attach-environment.json"))
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
"""
        result = subprocess.run(
            ["docker", "exec", "-i", container_name, "python3", "-c", script],
            input=json.dumps(environment),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise ValueError(f"Could not export attach environment: {result.stderr.strip()}")

    folder = posixpath.normpath(workspace_folder) if workspace_folder is not None else "/projects"
    uri = attached_container_uri(resolved_name, folder)
    if workspace_folder is not None:
        leaf = posixpath.basename(folder)
        if not leaf:
            raise ValueError("Workspace folder must have a directory name")
        link = posixpath.join("/workspaces", leaf)
        script = """
import pathlib
import sys

source = pathlib.Path(sys.argv[1])
link = pathlib.Path(sys.argv[2])
if not source.is_dir():
    sys.exit(f"Workspace directory does not exist: {source}")
if source != link:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() and link.readlink() == source:
        sys.exit(0)
    link.symlink_to(source, target_is_directory=True)
"""
        result = subprocess.run(
            ["docker", "exec", "--user", "0", container_name, "python3", "-c",
             script, folder, link],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            detail = result.stderr.strip()
            raise ValueError(
                f"Could not create workspace link {link!r}"
                + (f": {detail}" if detail else "")
            )

    command = [code_command]
    command.append("--reuse-window" if reuse_window else "--new-window")
    command.extend(["--folder-uri", uri])
    print("Running command:", " ".join(command))
    try:
        subprocess.run(command, check=True)
    except FileNotFoundError as exc:
        raise ValueError(
            f"Could not launch VS Code: {code_command!r} was not found"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"VS Code exited with status {exc.returncode}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="create a standalone container")
    run.add_argument(
        "--crates-root",
        default=os.environ.get("CRATES_ROOT"),
        required=not os.environ.get("CRATES_ROOT"),
    )
    run.add_argument("--image", default="buildcrate")
    run.add_argument("--name", help="Docker container name")
    run.add_argument("--x11", action="store_true", help="mount host X11 sockets and authorization")
    run.add_argument("--wayland", action="store_true", help="mount the host Wayland runtime directory")
    run.add_argument("--http-bind", default="127.0.0.1", help="IP address for the unauthenticated HTTP API")
    run.add_argument("--ssh-authorized-keys", help="public authorized-keys file; enables SSH")
    run.add_argument("--ssh-bind", help="SSH bind IP address (default: 127.0.0.1)")
    run.add_argument("--ssh-port", type=int, help="host SSH port (default: 2222)")
    devcontainer = subparsers.add_parser("devcontainer")
    devcontainer.add_argument("crates_root", type=Path)
    devcontainer.add_argument("repo_root", type=Path)
    attach = subparsers.add_parser(
        "attach",
        help="open an existing running container in VS Code",
    )
    attach.add_argument("container", help="container name or ID")
    attach.add_argument(
        "--workspace-folder",
        help="existing container folder to open in VS Code (default: /projects)",
    )
    attach.add_argument(
        "--reuse-window",
        action="store_true",
        help="open in the existing VS Code window",
    )
    attach.add_argument(
        "--env", action="append", default=[], metavar="NAME[=VALUE]",
        help="export a value to Buildcrate container Run/Debug (repeatable; defaults to host value)",
    )
    attach.add_argument(
        "--clear-env", action="store_true",
        help="clear previously exported Buildcrate Run/Debug variables",
    )
    subparsers.add_parser("check")
    args = parser.parse_args()
    try:
        if args.command == "devcontainer":
            compose_config(args.crates_root, args.repo_root)
        elif args.command == "attach":
            attach_container(
                args.container,
                args.workspace_folder,
                reuse_window=args.reuse_window,
                environment=environment_values(args.env) if args.env or args.clear_env else None,
            )
        elif args.command == "check":
            verify_mounts(
                Path(os.environ.get("CRATES_ROOT", "/crates")),
                Path(os.environ.get("BUILDCRATE_SOURCE_ROOT", "/source")),
            )
        else:
            mounts = host_mounts(Path(args.crates_root).expanduser())
            gui_mounts, environment = display_mounts(args.x11, args.wayland)
            mounts.extend(gui_mounts)
            command = ["docker", "run", "--rm", "-p", published_port(args.http_bind, 8000, 8000)]
            if args.ssh_authorized_keys is not None:
                keys = Path(args.ssh_authorized_keys).expanduser().resolve()
                if not keys.is_file() or "PRIVATE KEY" in keys.read_text(encoding="utf-8"):
                    raise ValueError(f"Expected a public authorized-keys file: {keys}")
                mounts.append((keys, "/run/buildcrate-authorized-keys:ro"))
                ssh_port = args.ssh_port if args.ssh_port is not None else 2222
                command.extend(["-p", published_port(args.ssh_bind or "127.0.0.1", ssh_port, 22)])
                environment["BUILDCRATE_SSH"] = "1"
            elif args.ssh_bind is not None or args.ssh_port is not None:
                raise ValueError("--ssh-bind and --ssh-port require --ssh-authorized-keys")
            if args.name:
                command.extend(["--name", args.name])
            for source, target in mounts:
                # The --volume form preserves commas in host paths.
                if ":" in str(source):
                    raise ValueError(f"Host path contains an unsupported colon: {source}")
                command.extend(["--volume", f"{source}:{target}"])
            for name, value in environment.items():
                command.extend(["--env", f"{name}={value}"])
            command.append(args.image)
            os.execvp(command[0], command)
    except (OSError, ValueError) as exc:
        print(f"Buildcrate startup: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
