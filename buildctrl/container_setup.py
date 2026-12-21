"""Prepare host bind mounts and validate them when the container starts."""

import argparse
import json
import os
import re
import sys
import subprocess
from pathlib import Path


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
    workspace_folder: str = "/workspaces/buildcrate",
) -> str:
    if not container_name:
        raise ValueError("Container name or ID is required")
    if not workspace_folder.startswith("/"):
        raise ValueError("Workspace folder must be an absolute container path")
    config = json.dumps(
        {"containerName": container_name, "settings": {}, "cwd": workspace_folder},
        separators=(",", ":"),
    )
    authority = config.encode("utf-8").hex()
    return f"vscode-remote://attached-container+{authority}{workspace_folder}"


def attach_container(
    container_name: str,
    workspace_folder: str = "/workspaces/buildcrate",
    *,
    reuse_window: bool = False,
    code_command: str = "code",
) -> None:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", container_name],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise ValueError(
            f"Could not find container {container_name!r}"
            + (f": {detail}" if detail else "")
        )
    if result.stdout.strip().lower() != "true":
        raise ValueError(f"Container {container_name!r} is not running")

    command = [code_command]
    command.append("--reuse-window" if reuse_window else "--new-window")
    command.append(attached_container_uri(container_name, workspace_folder))
    try:
        subprocess.run(command, check=True)
    except FileNotFoundError as exc:
        raise ValueError(
            f"Could not launch VS Code: {code_command!r} was not found"
        ) from exc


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
        default="/workspaces/buildcrate",
        help="existing container folder to open in VS Code",
    )
    attach.add_argument(
        "--reuse-window",
        action="store_true",
        help="open in the existing VS Code window",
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
            )
        elif args.command == "check":
            verify_mounts(
                Path(os.environ.get("CRATES_ROOT", "/crates")),
                Path(os.environ.get("BUILDCRATE_SOURCE_ROOT", "/source")),
            )
        else:
            mounts = host_mounts(Path(args.crates_root).expanduser())
            command = ["docker", "run", "--rm", "-p", "127.0.0.1:8000:8000"]
            if args.name:
                command.extend(["--name", args.name])
            for source, target in mounts:
                # The --volume form preserves commas in host paths.
                if ":" in str(source):
                    raise ValueError(f"Host path contains an unsupported colon: {source}")
                command.extend(["--volume", f"{source}:{target}"])
            command.append(args.image)
            os.execvp(command[0], command)
    except (OSError, ValueError) as exc:
        print(f"Buildcrate startup: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
