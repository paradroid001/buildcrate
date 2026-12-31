import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit
from unittest.mock import patch

from .container_setup import (
    attached_container_uri,
    attach_container,
    compose_config,
    host_mounts,
    main,
    mount_points,
    verify_mounts,
)


class ContainerSetupTests(unittest.TestCase):
    def test_explicit_workspace_creates_idempotent_link_before_launch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "project with spaces"
            source.mkdir()
            workspace_root = root / "workspaces"
            real_run = subprocess.run
            commands = []

            def run(command, **kwargs):
                commands.append(command)
                if command[:2] == ["docker", "inspect"]:
                    return subprocess.CompletedProcess(command, 0, "/buildcrate\ttrue\n", "")
                if command[:2] == ["docker", "exec"]:
                    self.assertEqual(command[2:5], ["--user", "0", "buildcrate"])
                    self.assertEqual(command[-2:], [str(source), f"/workspaces/{source.name}"])
                    return real_run(
                        [*command[5:-1], str(workspace_root / source.name)], **kwargs
                    )
                self.assertEqual(command[0], "code")
                self.assertEqual((workspace_root / source.name).readlink(), source)
                return subprocess.CompletedProcess(command, 0)

            with patch("buildctrl.container_setup.subprocess.run", side_effect=run):
                attach_container("buildcrate", f"{source}/")
                attach_container("buildcrate", str(source))
            self.assertEqual([command[1] for command in commands], [
                "inspect", "exec", "--new-window", "inspect", "exec", "--new-window",
            ])

    def test_workspace_link_conflict_and_missing_source_stop_attach(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "project"
            source.mkdir()
            workspace_root = root / "workspaces"
            workspace_root.mkdir()
            (workspace_root / source.name).mkdir()
            real_run = subprocess.run

            def run(command, **kwargs):
                if command[:2] == ["docker", "inspect"]:
                    return subprocess.CompletedProcess(command, 0, "/buildcrate\ttrue\n", "")
                self.assertEqual(command[:2], ["docker", "exec"])
                return real_run([*command[5:-1], str(workspace_root / source.name)], **kwargs)

            with patch("buildctrl.container_setup.subprocess.run", side_effect=run):
                with self.assertRaisesRegex(ValueError, "Could not create workspace link"):
                    attach_container("buildcrate", str(source))
                with self.assertRaisesRegex(ValueError, "Workspace directory does not exist"):
                    attach_container("buildcrate", str(root / "missing"))
            self.assertTrue((workspace_root / source.name).is_dir())
            self.assertFalse((workspace_root / source.name).is_symlink())

    def test_explicit_workspace_root_is_rejected(self) -> None:
        running = subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", "")
        with patch("buildctrl.container_setup.subprocess.run", return_value=running) as run:
            with self.assertRaisesRegex(ValueError, "must have a directory name"):
                attach_container("buildcrate", "/")
        self.assertEqual(run.call_count, 1)

    def test_workspace_already_under_workspaces_is_left_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "project"
            source.mkdir()
            real_run = subprocess.run

            def run(command, **kwargs):
                if command[:2] == ["docker", "inspect"]:
                    return subprocess.CompletedProcess(command, 0, "/buildcrate\ttrue\n", "")
                if command[:2] == ["docker", "exec"]:
                    return real_run([*command[5:-2], str(source), str(source)], **kwargs)
                return subprocess.CompletedProcess(command, 0)

            with patch("buildctrl.container_setup.subprocess.run", side_effect=run):
                attach_container("buildcrate", "/workspaces/project")
            self.assertTrue(source.is_dir())
            self.assertFalse(source.is_symlink())

    def test_attached_container_uri_encodes_vscode_remote_config(self) -> None:
        uri = attached_container_uri("buildcrate", "/workspaces/buildcrate")
        prefix = "vscode-remote://attached-container+"
        self.assertTrue(uri.startswith(prefix))
        encoded = uri[len(prefix):].rsplit("/workspaces/buildcrate", 1)[0]
        config = json.loads(bytes.fromhex(encoded))
        self.assertEqual(
            config,
            {
                "containerName": "/buildcrate",
                "settings": {},
                "cwd": "/workspaces/buildcrate",
            },
        )

    def test_attached_container_uri_normalizes_docker_name(self) -> None:
        self.assertEqual(
            attached_container_uri("buildcrate"),
            attached_container_uri("/buildcrate"),
        )
        with self.assertRaisesRegex(ValueError, "Container name or ID is required"):
            attached_container_uri("/")

    def test_attach_container_rejects_stopped_container_and_launches_running_one(
        self,
    ) -> None:
        stopped = subprocess.CompletedProcess([], 0, "/buildcrate\tfalse\n", "")
        with patch("buildctrl.container_setup.subprocess.run", return_value=stopped):
            with self.assertRaisesRegex(ValueError, "is not running"):
                attach_container("buildcrate")

        running = subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", "")
        launched = subprocess.CompletedProcess([], 0, "", "")
        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[running, launched],
        ) as run:
            attach_container("buildcrate", reuse_window=True)
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[:2], ["code", "--reuse-window"])
        self.assertEqual(command[2], "--folder-uri")
        self.assertTrue(command[3].startswith(
            "vscode-remote://attached-container+"
        ))

    def test_attach_container_opens_custom_internal_folder(self) -> None:
        running = subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", "")
        launched = subprocess.CompletedProcess([], 0, "", "")
        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[running, launched, launched],
        ) as run:
            attach_container(
                "buildcrate",
                workspace_folder="/projects/example",
                reuse_window=True,
            )

        command = run.call_args_list[2].args[0]
        self.assertEqual(command[2], "--folder-uri")
        uri = command[3]
        self.assertTrue(uri.endswith("/projects/example"))
        encoded = uri.removeprefix(
            "vscode-remote://attached-container+"
        ).removesuffix("/projects/example")
        config = json.loads(bytes.fromhex(encoded))
        self.assertEqual(config["cwd"], "/projects/example")

    def test_attach_resolves_container_id_and_escapes_workspace_path(self) -> None:
        running = subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", "")
        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[
                running,
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], 0),
            ],
        ) as run:
            attach_container("abc123", "/projects/a #1?%")

        command = run.call_args_list[2].args[0]
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["docker", "inspect", "--format", "{{.Name}}\t{{.State.Running}}", "abc123"],
        )
        self.assertEqual(command[:3], ["code", "--new-window", "--folder-uri"])
        uri = urlsplit(command[3])
        self.assertEqual(unquote(uri.path), "/projects/a #1?%")
        self.assertEqual((uri.query, uri.fragment), ("", ""))
        config = json.loads(bytes.fromhex(uri.netloc.removeprefix("attached-container+")))
        self.assertEqual(config["containerName"], "/buildcrate")

    def test_attach_defaults_to_projects_folder(self) -> None:
        running = subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", "")
        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[running, subprocess.CompletedProcess([], 0)],
        ) as run:
            with patch.object(sys, "argv", ["setup", "attach", "buildcrate"]):
                self.assertEqual(main(), 0)
        self.assertTrue(run.call_args_list[1].args[0][-1].endswith("/projects"))

    def test_attach_reports_invalid_inspection_and_vscode_failure(self) -> None:
        with patch(
            "buildctrl.container_setup.subprocess.run",
            return_value=subprocess.CompletedProcess([], 1, "", "permission denied"),
        ):
            with self.assertRaisesRegex(ValueError, "Could not inspect container.*permission denied"):
                attach_container("buildcrate")

        with patch(
            "buildctrl.container_setup.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "unexpected\n", ""),
        ):
            with self.assertRaisesRegex(ValueError, "Unexpected Docker inspection output"):
                attach_container("buildcrate")

        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", ""),
                subprocess.CalledProcessError(2, "code"),
            ],
        ):
            with self.assertRaisesRegex(ValueError, "VS Code exited with status 2"):
                attach_container("buildcrate")

    def test_attach_cli_passes_folder_uri_to_vscode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = root / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = inspect ]; then printf '/buildcrate\\ttrue\\n'; fi\n"
            )
            docker.chmod(0o755)
            code = root / "code"
            code.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            code.chmod(0o755)
            result = subprocess.run(
                [sys.executable, "-m", "buildctrl.container_setup", "attach",
                 "abc123", "--workspace-folder", "/projects/a #1"],
                env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                check=True,
            )
            window, option, uri = result.stdout.splitlines()
            self.assertEqual((window, option), ("--new-window", "--folder-uri"))
            parsed = urlsplit(uri)
            self.assertEqual(unquote(parsed.path), "/projects/a #1")
            config = json.loads(
                bytes.fromhex(parsed.netloc.removeprefix("attached-container+"))
            )
            self.assertEqual(config["containerName"], "/buildcrate")

    def test_devcontainer_and_launcher_use_same_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            source = root / "source, with spaces"
            repo = root / "repo"
            crates.mkdir()
            source.mkdir()
            (repo / ".devcontainer").mkdir(parents=True)
            (crates / "buildcrate_config.json").write_text(
                json.dumps({"mounts": [{"host": str(source), "name": "my source"}]}),
                encoding="utf-8",
            )
            compose_config(crates, repo)
            compose = json.loads(
                (repo / ".devcontainer" / "buildcrate.compose.json").read_text()
            )
            service = compose["services"]["buildcrate"]
            self.assertEqual(service["build"], {
                "context": "..",
                "dockerfile": "docker/Dockerfile_slim",
            })
            volumes = service["volumes"]
            self.assertEqual(
                [(volume["source"], volume["target"]) for volume in volumes[:2]],
                [(str(path), target) for path, target in host_mounts(crates)],
            )
            with patch.object(sys, "argv", ["setup", "run", "--crates-root", str(crates)]):
                with patch("os.execvp") as execute:
                    self.assertEqual(main(), 0)
            command = execute.call_args.args[1]
            self.assertIn(f"{source}:/source/my-source", command)

    def test_initializes_config_and_rejects_bad_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            crates = Path(directory)
            self.assertEqual(host_mounts(crates), [(crates.resolve(), "/crates")])
            config = crates / "buildcrate_config.json"
            self.assertEqual(json.loads(config.read_text()), {"mounts": []})
            config.write_text(json.dumps({"mounts": [directory, directory]}))
            with self.assertRaisesRegex(ValueError, "duplicate source mount name"):
                host_mounts(crates)
            config.write_text(json.dumps({"mounts": [str(crates / "missing")]}))
            with self.assertRaisesRegex(ValueError, "does not exist"):
                host_mounts(crates)
            config.write_text("{")
            with self.assertRaisesRegex(ValueError, "Could not read"):
                host_mounts(crates)

    def test_launcher_executes_docker_with_configured_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            source = crates / "source"
            source.mkdir(parents=True)
            (crates / "buildcrate_config.json").write_text(
                json.dumps({"mounts": ["source"]})
            )
            docker = root / "docker"
            docker.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            docker.chmod(0o755)
            result = subprocess.run(
                [sys.executable, "-m", "buildctrl.container_setup", "run",
                 "--crates-root", str(crates), "--image", "buildcrate-slim"],
                env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                result.stdout.splitlines(),
                ["run", "--rm", "-p", "127.0.0.1:8000:8000", "--volume", f"{crates}:/crates",
                 "--volume", f"{source}:/source/source", "buildcrate-slim"],
            )

    def test_remote_ssh_and_http_are_explicitly_published(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            keys = Path(directory) / "authorized_keys"
            keys.write_text("ssh-ed25519 AAAA example\n")
            with patch.object(sys, "argv", [
                "setup", "run", "--crates-root", directory,
                "--http-bind", "0.0.0.0", "--ssh-authorized-keys", str(keys),
                "--ssh-bind", "0.0.0.0", "--ssh-port", "22",
            ]), patch("os.execvp") as execute:
                self.assertEqual(main(), 0)
            command = execute.call_args.args[1]
            self.assertIn("0.0.0.0:8000:8000", command)
            self.assertIn("0.0.0.0:22:22", command)
            self.assertIn(f"{keys}:/run/buildcrate-authorized-keys:ro", command)
            self.assertIn("BUILDCRATE_SSH=1", command)

            with patch.object(sys, "argv", [
                "setup", "run", "--crates-root", directory, "--ssh-authorized-keys", str(keys),
            ]), patch("os.execvp") as execute:
                self.assertEqual(main(), 0)
            self.assertIn("127.0.0.1:2222:22", execute.call_args.args[1])

    def test_remote_ssh_rejects_bad_options_and_private_keys(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            keys = Path(directory) / "keys"
            keys.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
            cases = [
                ["--ssh-bind", "0.0.0.0"],
                ["--ssh-port", "22"],
                ["--ssh-authorized-keys", str(keys)],
                ["--http-bind", "not-an-address"],
            ]
            for arguments in cases:
                with self.subTest(arguments=arguments), patch.object(sys, "argv", [
                    "setup", "run", "--crates-root", directory, *arguments,
                ]), patch("os.execvp") as execute:
                    self.assertEqual(main(), 1)
                    execute.assert_not_called()
            keys.write_text("ssh-ed25519 AAAA example\n")
            with patch.object(sys, "argv", [
                "setup", "run", "--crates-root", directory,
                "--ssh-authorized-keys", str(keys), "--ssh-port", "65536",
            ]), patch("os.execvp") as execute:
                self.assertEqual(main(), 1)
                execute.assert_not_called()

    def test_wayland_launcher_mounts_runtime_and_exports_display(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            runtime = root / "runtime"
            crates.mkdir()
            runtime.mkdir()
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(runtime / "wayland-7"))
                with patch.dict(os.environ, {
                    "XDG_RUNTIME_DIR": str(runtime), "WAYLAND_DISPLAY": "wayland-7",
                }), patch.object(sys, "argv", [
                    "setup", "run", "--crates-root", str(crates), "--wayland",
                ]), patch("os.execvp") as execute:
                    self.assertEqual(main(), 0)
                command = execute.call_args.args[1]
                self.assertIn(f"{runtime}:{runtime}", command)
                self.assertIn(f"XDG_RUNTIME_DIR={runtime}", command)
                self.assertIn("WAYLAND_DISPLAY=wayland-7", command)

    def test_display_forwarding_is_opt_in_and_rejects_missing_wayland_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {
                "XDG_RUNTIME_DIR": directory, "WAYLAND_DISPLAY": "missing",
            }), patch.object(sys, "argv", [
                "setup", "run", "--crates-root", directory, "--wayland",
            ]), patch("os.execvp") as execute:
                self.assertEqual(main(), 1)
                execute.assert_not_called()

    def test_x11_launcher_mounts_socket_and_read_only_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authority = root / "xauth"
            authority.write_text("test")
            original_is_dir = Path.is_dir
            def is_dir(path):
                return path == Path("/tmp/.X11-unix") or original_is_dir(path)
            with patch.dict(os.environ, {"DISPLAY": ":3", "XAUTHORITY": str(authority)}), \
                 patch.object(Path, "is_dir", is_dir), \
                 patch.object(sys, "argv", ["setup", "run", "--crates-root", directory, "--x11"]), \
                 patch("os.execvp") as execute:
                self.assertEqual(main(), 0)
            command = execute.call_args.args[1]
            self.assertIn("/tmp/.X11-unix:/tmp/.X11-unix", command)
            self.assertIn(f"{authority}:{authority}:ro", command)
            self.assertIn("DISPLAY=:3", command)
            self.assertIn(f"XAUTHORITY={authority}", command)

    def test_x11_rejects_missing_explicit_authority(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            original_is_dir = Path.is_dir
            def is_dir(path):
                return path == Path("/tmp/.X11-unix") or original_is_dir(path)
            with patch.dict(os.environ, {"DISPLAY": ":0", "XAUTHORITY": f"{directory}/missing"}), \
                 patch.object(Path, "is_dir", is_dir), \
                 patch.object(sys, "argv", ["setup", "run", "--crates-root", directory, "--x11"]), \
                 patch("os.execvp") as execute:
                self.assertEqual(main(), 1)
                execute.assert_not_called()

    def test_attach_exports_variables_over_stdin_and_clears_them(self) -> None:
        running = subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", "")
        success = subprocess.CompletedProcess([], 0, "", "")
        with patch.dict(os.environ, {"DISPLAY": ":5"}), \
             patch.object(sys, "argv", ["setup", "attach", "buildcrate", "--env", "DISPLAY", "--env", "TEST=a=b"]), \
             patch("buildctrl.container_setup.subprocess.run", side_effect=[running, success, success]) as run:
            self.assertEqual(main(), 0)
        invocation = run.call_args_list[1]
        self.assertEqual(invocation.args[0][:4], ["docker", "exec", "-i", "buildcrate"])
        self.assertEqual(json.loads(invocation.kwargs["input"]), {"DISPLAY": ":5", "TEST": "a=b"})
        self.assertNotIn(":5", str(invocation.args))

        with patch.object(sys, "argv", ["setup", "attach", "buildcrate", "--clear-env"]), \
             patch("buildctrl.container_setup.subprocess.run", side_effect=[running, success, success]) as run:
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(run.call_args_list[1].kwargs["input"]), {})

    def test_attach_rejects_invalid_or_unset_variables(self) -> None:
        for value in ("BAD-NAME=1", "BUILDCRATE_VARIABLE_NOT_SET"):
            with self.subTest(value=value), patch.dict(os.environ, {}, clear=True), \
                 patch.object(sys, "argv", ["setup", "attach", "buildcrate", "--env", value]), \
                 patch("buildctrl.container_setup.subprocess.run") as run:
                self.assertEqual(main(), 1)
                run.assert_not_called()

    def test_attach_environment_file_is_private_and_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / ".buildcrate-attach-environment.json"
            real_run = subprocess.run

            def run(command, **kwargs):
                if command[:2] == ["docker", "inspect"]:
                    return subprocess.CompletedProcess(command, 0, "/buildcrate\ttrue\n", "")
                if command[:3] == ["docker", "exec", "-i"]:
                    script = command[-1].replace('directory = "/projects"', f"directory = {directory!r}")
                    return real_run([sys.executable, "-c", script], **kwargs)
                return subprocess.CompletedProcess(command, 0)

            with patch("buildctrl.container_setup.subprocess.run", side_effect=run):
                attach_container("buildcrate", environment={"DISPLAY": ":1"})
                self.assertEqual(json.loads(target.read_text()), {"DISPLAY": ":1"})
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                attach_container("buildcrate", environment={})
                self.assertEqual(json.loads(target.read_text()), {})
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_attach_stops_if_export_fails(self) -> None:
        with patch("buildctrl.container_setup.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 0, "/buildcrate\ttrue\n", ""),
            subprocess.CompletedProcess([], 1, "", "permission denied"),
        ]) as run:
            with self.assertRaisesRegex(ValueError, "Could not export attach environment.*permission denied"):
                attach_container("buildcrate", environment={"DISPLAY": ":1"})
            self.assertEqual(run.call_count, 2)

    def test_relaunch_reads_changed_mounts_without_building_an_image(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            source = root / "source"
            crates.mkdir()
            source.mkdir()
            config = crates / "buildcrate_config.json"
            argv = ["setup", "run", "--crates-root", str(crates), "--name", "buildcrate"]
            with patch.object(sys, "argv", argv), patch("os.execvp") as execute:
                self.assertEqual(main(), 0)
                config.write_text(json.dumps({"mounts": [str(source)]}))
                self.assertEqual(main(), 0)
                config.write_text(json.dumps({"mounts": []}))
                self.assertEqual(main(), 0)
            commands = [call.args[1] for call in execute.call_args_list]
            self.assertTrue(all(command[:2] == ["docker", "run"] for command in commands))
            self.assertTrue(all("--name" in command for command in commands))
            volume = f"{source}:/source/source"
            self.assertNotIn(volume, commands[0])
            self.assertIn(volume, commands[1])
            self.assertNotIn(volume, commands[2])

    def test_startup_rejects_unmounted_storage_and_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            crates = Path(directory)
            (crates / "buildcrate_config.json").write_text(
                json.dumps({"mounts": ["/host/project"]})
            )
            with patch("buildctrl.container_setup.mount_points", return_value=set()):
                with self.assertRaisesRegex(ValueError, "Storage directory is not mounted"):
                    verify_mounts(crates, crates / "source")
            with patch("buildctrl.container_setup.mount_points", return_value={crates}):
                with self.assertRaisesRegex(ValueError, "source/project"):
                    verify_mounts(crates, crates / "source")
            with patch(
                "buildctrl.container_setup.mount_points",
                return_value={crates, crates / "source/project"},
            ):
                verify_mounts(crates, crates / "source")

    def test_mountinfo_decodes_escaped_mount_paths(self) -> None:
        with patch.object(
            Path, "read_text", return_value=r"1 0 0:1 / /source/my\040project rw - ext4 /dev/x rw"
        ):
            self.assertEqual(mount_points(), {Path("/source/my project")})

    def test_check_command_fails_before_application_starts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-m", "buildctrl.container_setup", "check"],
                env={**os.environ, "CRATES_ROOT": directory},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Storage directory is not mounted", result.stderr)

    def test_entrypoint_restores_projects_before_running_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            projects = root / "projects"
            source = root / "missing-source"
            (crates / "example").mkdir(parents=True)
            (crates / "buildcrate_config.json").write_text(json.dumps({
                "projects": [{"name": "example", "source_directory": str(source)}],
            }))
            python = root / "python3"
            python.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = /buildctrl/container_setup.py ]; then exit 0; fi\n'
                f'exec "{sys.executable}" "$@"\n'
            )
            python.chmod(0o755)
            entrypoint = Path(__file__).resolve().parents[1] / "docker" / "entrypoint.sh"
            env = {
                **os.environ,
                "PATH": f"{root}:{os.environ['PATH']}",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                "CRATES_ROOT": str(crates),
                "BUILDCRATE_PROJECTS_ROOT": str(projects),
            }
            for _ in range(2):
                result = subprocess.run(
                    ["sh", str(entrypoint), "sh", "-c",
                     'test -L "$BUILDCRATE_PROJECTS_ROOT/example/src" && '
                     'test -L "$BUILDCRATE_PROJECTS_ROOT/example/.crate"'],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((projects / "example" / "src").readlink(), source)
            self.assertEqual((projects / "example" / ".crate").resolve(), crates / "example")

    def test_entrypoint_does_not_run_command_when_restoration_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            crates.mkdir()
            (crates / "buildcrate_config.json").write_text(json.dumps({
                "projects": [{"name": "example", "source_directory": "/source/example"}],
            }))
            python = root / "python3"
            python.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = /buildctrl/container_setup.py ]; then exit 0; fi\n'
                f'exec "{sys.executable}" "$@"\n'
            )
            python.chmod(0o755)
            entrypoint = Path(__file__).resolve().parents[1] / "docker" / "entrypoint.sh"
            result = subprocess.run(
                ["sh", str(entrypoint), "sh", "-c", "echo command-ran"],
                env={
                    **os.environ,
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                    "CRATES_ROOT": str(crates),
                    "BUILDCRATE_PROJECTS_ROOT": str(root / "projects"),
                },
                capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("storage directory is missing", result.stderr)
            self.assertNotIn("command-ran", result.stdout)
