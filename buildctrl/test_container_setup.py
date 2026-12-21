import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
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
    def test_attached_container_uri_encodes_vscode_remote_config(self) -> None:
        uri = attached_container_uri("buildcrate", "/workspaces/buildcrate")
        prefix = "vscode-remote://attached-container+"
        self.assertTrue(uri.startswith(prefix))
        encoded = uri[len(prefix):].rsplit("/workspaces/buildcrate", 1)[0]
        config = json.loads(bytes.fromhex(encoded))
        self.assertEqual(
            config,
            {
                "containerName": "buildcrate",
                "settings": {},
                "cwd": "/workspaces/buildcrate",
            },
        )

    def test_attach_container_rejects_stopped_container_and_launches_running_one(
        self,
    ) -> None:
        stopped = subprocess.CompletedProcess([], 0, "false\n", "")
        with patch("buildctrl.container_setup.subprocess.run", return_value=stopped):
            with self.assertRaisesRegex(ValueError, "is not running"):
                attach_container("buildcrate")

        running = subprocess.CompletedProcess([], 0, "true\n", "")
        launched = subprocess.CompletedProcess([], 0, "", "")
        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[running, launched],
        ) as run:
            attach_container("buildcrate", reuse_window=True)
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[:2], ["code", "--reuse-window"])
        self.assertTrue(command[2].startswith(
            "vscode-remote://attached-container+"
        ))

    def test_attach_container_opens_custom_internal_folder(self) -> None:
        running = subprocess.CompletedProcess([], 0, "true\n", "")
        launched = subprocess.CompletedProcess([], 0, "", "")
        with patch(
            "buildctrl.container_setup.subprocess.run",
            side_effect=[running, launched],
        ) as run:
            attach_container(
                "buildcrate",
                workspace_folder="/projects/example",
                reuse_window=True,
            )

        command = run.call_args_list[1].args[0]
        uri = command[2]
        self.assertTrue(uri.endswith("/projects/example"))
        encoded = uri.removeprefix(
            "vscode-remote://attached-container+"
        ).removesuffix("/projects/example")
        config = json.loads(bytes.fromhex(encoded))
        self.assertEqual(config["cwd"], "/projects/example")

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
