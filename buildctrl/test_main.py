import io
import json
import os
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from .main import app
from .projects import (
    _build_records,
    _build_records_lock,
    _link_compile_commands,
    get_build_log,
    get_crates_root,
    get_project_snapshot,
    start_project_build,
)
from .tooling import get_tool_snapshot


class BuildctrlEndpointsTests(TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_crates_root_creates_persistent_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            crates_root = Path(directory) / "crates"
            with patch.dict(
                os.environ,
                {"CRATES_ROOT": str(crates_root)},
            ):
                resolved = get_crates_root()
            config_path = crates_root / "buildcrate_config.json"

            self.assertEqual(resolved, crates_root.resolve())
            self.assertTrue(config_path.is_file())
            self.assertEqual(
                json.loads(config_path.read_text(encoding="utf-8")),
                {"mounts": []},
            )

    def test_mount_api_preserves_host_paths_without_container_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for host in (
                str(root / "host-only" / "gamedev"),
                "sources/gamedev",
                "~/devel/gamedev",
            ):
                with self.subTest(host=host), patch.dict(
                    os.environ, {"CRATES_ROOT": str(root / "crates")}
                ):
                    response = self.client.post("/api/mounts", json={"host": host})
                    self.assertEqual(response.status_code, 201, response.text)
                    expected = {
                        "host": host,
                        "name": "gamedev",
                        "target": "/source/gamedev",
                    }
                    self.assertEqual(response.json(), expected)
                    self.assertEqual(
                        self.client.get("/api/mounts").json(), [expected]
                    )
                    config = json.loads(
                        (root / "crates" / "buildcrate_config.json").read_text()
                    )
                    self.assertEqual(
                        config["mounts"], [{"host": host, "name": "gamedev"}]
                    )
                    duplicate = self.client.post(
                        "/api/mounts", json={"host": host}
                    )
                    self.assertEqual(duplicate.status_code, 409)
                    removed = self.client.delete("/api/mounts/gamedev")
                    self.assertEqual(removed.status_code, 204)
                    self.assertEqual(self.client.get("/api/mounts").json(), [])

    def test_project_survives_container_recreation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            projects = root / "projects"
            source = root / "source"
            source.mkdir()
            with patch.dict(os.environ, {
                "CRATES_ROOT": str(crates),
                "BUILDCRATE_PROJECTS_ROOT": str(projects),
            }):
                with TestClient(app) as client:
                    response = client.post(
                        "/api/projects",
                        json={"name": "example", "source_directory": str(source)},
                    )
                    self.assertEqual(response.status_code, 201, response.text)
                project = projects / "example"
                (project / "src").unlink()
                (project / ".crate").unlink()
                project.rmdir()
                with TestClient(app) as client:
                    restored = client.get("/api/projects").json()["projects"]
                    self.assertEqual([item["name"] for item in restored], ["example"])
                    self.assertTrue(restored[0]["source_available"])
                self.assertEqual((project / "src").resolve(), source)
                self.assertEqual((project / ".crate").resolve(), crates / "example")

    def test_application_restores_projects_with_missing_source_on_startup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            projects = root / "projects"
            source = root / "missing-source"
            (crates / "example").mkdir(parents=True)
            (crates / "buildcrate_config.json").write_text(json.dumps({
                "mounts": [],
                "projects": [{"name": "example", "source_directory": str(source)}],
            }))
            with patch.dict(os.environ, {
                "CRATES_ROOT": str(crates),
                "BUILDCRATE_PROJECTS_ROOT": str(projects),
            }):
                for _ in range(2):
                    with TestClient(app) as client:
                        project = client.get("/api/projects").json()["projects"][0]
                        self.assertEqual(project["name"], "example")
                        self.assertFalse(project["source_available"])
                self.assertEqual((projects / "example" / "src").readlink(), source)
                self.assertEqual((projects / "example" / ".crate").resolve(), crates / "example")

    def test_application_does_not_overwrite_existing_project_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            crates = root / "crates"
            project = root / "projects" / "example"
            (crates / "example").mkdir(parents=True)
            project.mkdir(parents=True)
            existing = project / "src"
            existing.write_text("keep")
            (crates / "buildcrate_config.json").write_text(json.dumps({
                "projects": [{"name": "example", "source_directory": "/source/example"}],
            }))
            with patch.dict(os.environ, {
                "CRATES_ROOT": str(crates),
                "BUILDCRATE_PROJECTS_ROOT": str(root / "projects"),
            }):
                with self.assertRaisesRegex(ValueError, "not a symlink"):
                    with TestClient(app):
                        pass
            self.assertEqual(existing.read_text(), "keep")

    def test_api_returns_tool_snapshot(self) -> None:
        response = self.client.get("/api/")

        self.assertEqual(response.status_code, 200)
        snapshot = response.json()
        self.assertEqual(
            set(snapshot["tools"]),
            {"compilation", "building", "documentation", "runtime_testing"},
        )
        gcc = next(
            tool for tool in snapshot["tools"]["compilation"]
            if tool["command"] == "gcc"
        )
        self.assertTrue(gcc["available"])
        self.assertIsNotNone(gcc["version"])
        doxygen = next(
            tool for tool in snapshot["tools"]["documentation"]
            if tool["command"] == "doxygen"
        )
        self.assertTrue(doxygen["available"])
        emcc = next(
            tool for tool in snapshot["tools"]["compilation"]
            if tool["command"] == "emcc"
        )
        self.assertTrue(emcc["available"])

    def test_dashboard_renders_same_tool_categories(self) -> None:
        response = self.client.get("/dashboard/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("Buildcrate tools", response.text)
        self.assertIn('name="source_directory"', response.text)
        self.assertIn('id="source-directory"', response.text)
        self.assertNotIn('name="crate_directory"', response.text)
        self.assertIn("Compilation", response.text)
        self.assertIn("Runtime Testing", response.text)
        self.assertIn("GCC", response.text)
        self.assertIn('href="/static/themes.css?v=2"', response.text)
        self.assertIn('data-theme-select', response.text)
        self.assertIn("Terminal Green", response.text)
        self.assertIn("Solarized Dark", response.text)
        self.assertIn("Dracula", response.text)
        self.assertIn("Synthwave", response.text)
        self.assertIn("Industrial Amber", response.text)
        self.assertIn("Midnight Blue", response.text)
        self.assertIn("Forest", response.text)
        self.assertIn("Rose Light", response.text)
        self.assertIn("Paper", response.text)

    def test_dashboard_separates_content_into_accessible_tabs(self) -> None:
        response = self.client.get("/dashboard/")

        self.assertEqual(response.status_code, 200)
        self.assertIn('role="tablist"', response.text)
        for name in ("overview", "projects", "toolchain", "setup"):
            self.assertIn(f'id="tab-{name}"', response.text)
            self.assertIn(f'id="panel-{name}"', response.text)
            self.assertIn(f'aria-controls="panel-{name}"', response.text)
        self.assertIn('src="/static/dashboard-tabs.js"', response.text)
        self.assertEqual(
            self.client.get("/static/dashboard-tabs.js").status_code,
            200,
        )

    def test_dashboard_includes_system_overview(self) -> None:
        response = self.client.get("/dashboard/")

        self.assertIn("Host resource usage", response.text)
        self.assertIn("Recent build results", response.text)
        self.assertIn('/static/dashboard-stats.js', response.text)

    def test_system_resources_reports_cpu_counters_and_memory_bytes(self) -> None:
        def read_proc(path):
            if path == Path("/proc/stat"):
                return "cpu 100 20 30 400 50 6 7 8 9 10\n"
            if path == Path("/proc/meminfo"):
                return "MemTotal: 1000 kB\nMemAvailable: 250 kB\n"
            raise AssertionError(path)

        with patch.object(Path, "read_text", read_proc):
            response = self.client.get("/api/system/resources")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "cpu_total": 621,
            "cpu_idle": 450,
            "memory_total_bytes": 1024000,
            "memory_available_bytes": 256000,
        })

    def test_system_resources_surfaces_unavailable_statistics(self) -> None:
        with patch.object(Path, "read_text", side_effect=OSError("unavailable")):
            response = self.client.get("/api/system/resources")

        self.assertEqual(response.status_code, 503)
        self.assertIn("unavailable", response.json()["detail"])

    def test_dashboard_shows_host_attach_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {
                "CRATES_ROOT": str(Path(directory) / "crates"),
                "BUILDCRATE_PROJECTS_ROOT": str(Path(directory) / "projects"),
            }):
                response = self.client.get("/dashboard/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "python3 buildctrl/container_setup.py attach buildcrate "
            "--workspace-folder /projects/example",
            response.text,
        )
        self.assertIn("Docker host", response.text)
        self.assertIn("Dev Containers extension", response.text)
        self.assertIn(
            'href="/dashboard/downloads/buildcrate-tools.vsix"',
            response.text,
        )
        self.assertIn("--env XDG_RUNTIME_DIR --env WAYLAND_DISPLAY", response.text)
        self.assertIn("--ssh-authorized-keys", response.text)

    def test_dashboard_downloads_built_vscode_extension(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vsix = Path(directory) / "buildcrate-tools.vsix"
            vsix.write_bytes(b"PK\x03\x04buildcrate")

            with patch("buildctrl.dashboard.VSIX_PATH", vsix):
                response = self.client.get(
                    "/dashboard/downloads/buildcrate-tools.vsix"
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"PK\x03\x04buildcrate")
        self.assertIn(
            "attachment; filename=\"buildcrate-tools.vsix\"",
            response.headers["content-disposition"],
        )

    def test_dashboard_reports_missing_vscode_extension_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "buildctrl.dashboard.VSIX_PATH",
                Path(directory) / "missing.vsix",
            ):
                response = self.client.get(
                    "/dashboard/downloads/buildcrate-tools.vsix"
                )

        self.assertEqual(response.status_code, 404)
        self.assertIn("not available", response.json()["detail"])

    def test_theme_assets_are_served(self) -> None:
        css = self.client.get("/static/themes.css")
        javascript = self.client.get("/static/themes.js")

        self.assertEqual(css.status_code, 200)
        for theme in (
            "nord",
            "solarized-dark",
            "solarized-light",
            "dracula",
            "synthwave",
            "amber",
            "midnight",
            "forest",
            "rose",
            "paper",
        ):
            self.assertIn(f'[data-theme="{theme}"]', css.text)
        self.assertEqual(javascript.status_code, 200)
        self.assertIn("window.localStorage", javascript.text)
        self.assertIn("[...select.options]", javascript.text)

    def test_dashboard_links_to_separate_project_page(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / ".crates" / "sample" / "src"
            source.mkdir(parents=True)
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(sample LANGUAGES CXX)\n"
            )

            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                dashboard = self.client.get("/dashboard/")
                project = self.client.get("/dashboard/projects/sample")
                missing = self.client.get("/dashboard/projects/missing")

        self.assertEqual(dashboard.status_code, 200)
        self.assertIn('href="/dashboard/projects/sample"', dashboard.text)
        self.assertNotIn("build-console", dashboard.text)
        self.assertEqual(project.status_code, 200)
        self.assertIn("<h1>sample</h1>", project.text)
        self.assertIn("build-console", project.text)
        self.assertIn("run-tests", project.text)
        self.assertIn("test-chart", project.text)
        self.assertIn("duration-chart", project.text)
        self.assertIn("tests-chart", project.text)
        self.assertIn("duration-legend", project.text)
        self.assertIn("point.kit", project.text)
        self.assertEqual(missing.status_code, 404)

    def test_root_redirects_to_dashboard(self) -> None:
        response = self.client.get("/", follow_redirects=False)

        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/dashboard/")

    def test_catalog_can_add_new_tool_without_code_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "future-compiler"
            executable.write_text("#!/bin/sh\necho future-compiler 1.2.3\n")
            executable.chmod(0o755)
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({
                "search_roots": [directory],
                "tools": [{
                    "name": "Future compiler",
                    "category": "compilation",
                    "command": "future-compiler",
                }],
            }))

            with patch.dict(
                os.environ,
                {"BUILDCTRL_TOOL_CATALOG": str(catalog)},
            ):
                snapshot = get_tool_snapshot()

        tool = snapshot.tools.compilation[0]
        self.assertEqual(tool.path, str(executable))
        self.assertEqual(tool.version, "future-compiler 1.2.3")

    def test_cmake_project_builds_into_matching_output_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project_root = root / ".crates" / "sample"
            project = project_root / "src"
            project.mkdir(parents=True)
            crate = project_root / "crate"
            crate.mkdir(parents=True)
            (crate / "build").mkdir()
            (project / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(sample LANGUAGES CXX)\n"
                "set(CMAKE_EXPORT_COMPILE_COMMANDS ON)\n"
                "add_executable(sample main.cpp)\n"
            )
            (project / "main.cpp").write_text(
                "int main() { return 0; }\n"
            )
            subprocess.run(["git", "init"], cwd=project, check=True, capture_output=True)
            subprocess.run(
                ["git", "symbolic-ref", "HEAD", "refs/heads/timeline"],
                cwd=project, check=True, capture_output=True,
            )
            subprocess.run(
                ["git", "-c", "user.name=Buildcrate", "-c", "user.email=buildcrate@example.invalid",
                 "commit", "--allow-empty", "-m", "Initial"],
                cwd=project, check=True, capture_output=True,
            )

            with patch.dict(
                os.environ,
                {
                    "BUILDCRATE_PROJECTS_ROOT": str(root),
                },
            ):
                snapshot = get_project_snapshot()
                kit = snapshot.projects[0].kits[0]
                job = start_project_build("sample", kit, "Release")
                invalid_job = start_project_build("../sample", "linux", "Debug")

            self.assertEqual(snapshot.projects[0].name, "sample")
            self.assertEqual(snapshot.projects[0].git_branch, "timeline")
            self.assertIsNotNone(snapshot.projects[0].git_commit)
            self.assertRegex(kit, r"^linux-gcc-\d")
            self.assertIsNotNone(job)
            assert job is not None
            self.assertEqual(job.kit, kit)
            self.assertEqual(job.variant, "Release")
            self.assertEqual(job.target, "all")
            for _ in range(200):
                update = get_build_log(job.id)
                assert update is not None
                if update.finished:
                    break
                time.sleep(0.01)
            self.assertEqual(update.status, "succeeded")
            self.assertTrue(
                (
                    crate / "build" / kit / "Release" / "sample"
                ).is_file()
            )
            self.assertTrue((project / "compile_commands.json").is_symlink())
            self.assertEqual(
                (project / "compile_commands.json").resolve(),
                (crate / "build" / kit / "Release" / "compile_commands.json").resolve(),
            )
            self.assertEqual(
                snapshot.projects[0].configuration_directory,
                str(crate),
            )
            self.assertTrue((crate / "kits.json").is_file())
            self.assertTrue(
                (crate / "logs" / f"{job.id}.log").is_file()
            )
            self.assertTrue((crate / "history.json").is_file())
            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                history_response = self.client.get("/api/projects/sample/history")
            self.assertEqual(history_response.status_code, 200, history_response.text)
            history = history_response.json()["builds"]
            self.assertEqual(history[0]["git_branch"], "timeline")
            self.assertIsNotNone(history[0]["git_commit"])
            self.assertGreater(history[0]["files_built"], 0)
            self.assertGreater(history[0]["objects_built"], 0)
            self.assertIsNone(invalid_job)

    def test_compile_commands_link_updates_and_preserves_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            project = root / "src"
            project.symlink_to(source, target_is_directory=True)
            first = root / "build" / "Debug"
            second = root / "build" / "Release"
            first.mkdir(parents=True)
            second.mkdir(parents=True)
            link = project / "compile_commands.json"

            self.assertFalse(_link_compile_commands(project, first))
            self.assertFalse(link.exists())
            (first / "compile_commands.json").write_text("[]")
            (second / "compile_commands.json").write_text("[]")
            self.assertTrue(_link_compile_commands(project, first))
            self.assertEqual(link.resolve(), first / "compile_commands.json")
            self.assertTrue(_link_compile_commands(project, second))
            self.assertEqual(link.resolve(), second / "compile_commands.json")
            link.unlink()
            link.write_text("user-owned")
            with self.assertRaises(FileExistsError):
                _link_compile_commands(project, first)
            self.assertEqual(link.read_text(), "user-owned")

    def test_build_logs_compile_commands_link_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / ".crates" / "sample" / "src"
            project.mkdir(parents=True)
            (project / "Makefile").write_text(
                "all:\n"
                '\tmkdir -p "$(BUILD_DIR)"\n'
                '\tprintf "[]" > "$(BUILD_DIR)/compile_commands.json"\n'
            )
            existing = project / "compile_commands.json"
            existing.write_text("user-owned")
            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                kit = get_project_snapshot().projects[0].kits[0]
                job = start_project_build("sample", kit, "Debug")
                assert job is not None
                for _ in range(200):
                    update = get_build_log(job.id)
                    assert update is not None
                    if update.finished:
                        break
                    time.sleep(0.01)
                self.assertEqual(update.status, "succeeded")
                self.assertIn("Could not link source compile_commands.json", update.log)
                self.assertEqual(existing.read_text(), "user-owned")

    def test_build_job_streams_log_until_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / ".crates" / "example" / "src"
            project.mkdir(parents=True)
            (project / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(stream LANGUAGES CXX)\n"
                "add_executable(hello main.cpp)\n"
            )
            (project / "main.cpp").write_text("int main() { return 0; }\n")

            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                kit = self.client.get("/api/projects").json()["projects"][0]["kits"][0]
                response = self.client.post(
                    "/api/projects/example/build",
                    json={"kit": kit, "variant": "Debug", "target": "hello"},
                )
                self.assertEqual(response.status_code, 202)
                job = response.json()
                offset = 0
                log = ""
                for _ in range(100):
                    update = self.client.get(
                        f"/api/logs/{job['id']}",
                        params={"offset": offset},
                    )
                    self.assertEqual(update.status_code, 200)
                    payload = update.json()
                    log += payload["log"]
                    offset = payload["next_offset"]
                    if payload["finished"]:
                        break
                    time.sleep(0.05)

                listing = self.client.get(
                    "/api/projects/example/outputs",
                    params={"path": f"{kit}/Debug"},
                )
                with _build_records_lock:
                    _build_records.pop(job["id"], None)
                persisted = self.client.get(
                    f"/api/logs/{job['id']}",
                    params={"offset": 0},
                )

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(persisted.status_code, 200)
        self.assertTrue(persisted.json()["finished"])
        self.assertIn(
            "hello",
            [entry["name"] for entry in listing.json()["entries"]],
        )

        self.assertTrue(payload["finished"])
        self.assertEqual(payload["status"], "succeeded")
        self.assertIn("$ cmake", log)
        self.assertIn("Built target hello", log)

    def test_build_job_can_run_tests_and_return_graphable_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / ".crates" / "tested" / "src"
            source.mkdir(parents=True)
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(tested LANGUAGES CXX)\n"
                "enable_testing()\n"
                "add_executable(always_true main.cpp)\n"
                "add_test(NAME always_true COMMAND always_true)\n"
            )
            (source / "main.cpp").write_text("int main() { return 0; }\n")

            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                kit = self.client.get("/api/projects").json()["projects"][0]["kits"][0]
                response = self.client.post(
                    "/api/projects/tested/build",
                    json={
                        "kit": kit,
                        "variant": "Debug",
                        "target": "all",
                        "run_tests": True,
                    },
                )
                job = response.json()
                for _ in range(100):
                    update = self.client.get(
                        f"/api/logs/{job['id']}"
                    ).json()
                    if update["finished"]:
                        break
                    time.sleep(0.05)
                second_response = self.client.post(
                    "/api/projects/tested/build",
                    json={
                        "kit": kit,
                        "variant": "Release",
                        "target": "all",
                    },
                )
                second_job = second_response.json()
                for _ in range(100):
                    second_update = self.client.get(
                        f"/api/logs/{second_job['id']}"
                    ).json()
                    if second_update["finished"]:
                        break
                    time.sleep(0.05)
                history_response = self.client.get(
                    "/api/projects/tested/history"
                )
                history_file = root / ".crates" / "tested" / "crate" / "history.json"
                stored_history = json.loads(history_file.read_text())

        self.assertTrue(job["run_tests"])
        self.assertEqual(update["status"], "succeeded")
        self.assertEqual(update["tests"]["total"], 1)
        self.assertEqual(update["tests"]["passed"], 1)
        self.assertEqual(update["tests"]["failed"], 0)
        self.assertEqual(history_response.status_code, 200)
        self.assertEqual(history_response.json()["project"], "tested")
        self.assertEqual(len(history_response.json()["builds"]), 2)
        self.assertGreater(
            history_response.json()["builds"][0]["duration_seconds"],
            0,
        )
        self.assertEqual(
            [item["variant"] for item in stored_history["builds"]],
            ["Debug", "Release"],
        )
        self.assertEqual(stored_history["builds"][0]["status"], "succeeded")
        self.assertEqual(stored_history["builds"][0]["tests"]["total"], 1)
        self.assertIsNone(stored_history["builds"][1]["tests"])

    def test_project_options_follow_available_tools_and_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / ".crates" / "options" / "src"
            source.mkdir(parents=True)
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(options LANGUAGES CXX)\n"
                "add_executable(primary main.cpp)\n"
                "add_library(helper STATIC helper.cpp)\n"
            )
            (source / "main.cpp").write_text("int main() { return 0; }\n")
            (source / "helper.cpp").write_text("int helper() { return 1; }\n")

            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                kit = self.client.get("/api/projects").json()["projects"][0]["kits"][0]
                response = self.client.get(
                    "/api/projects/options/options",
                    params={"kit": kit, "variant": "Debug"},
                )
                self.assertFalse(
                    (root / ".crates" / "options" / "crate" / "build" / kit / "Debug" / "CMakeCache.txt").exists()
                )
                invalid_target = self.client.post(
                    "/api/projects/options/build",
                    json={
                        "kit": kit,
                        "variant": "Debug",
                        "target": "not-a-target",
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(invalid_target.status_code, 400)
        options = response.json()
        self.assertRegex(options["kits"][0], r"^linux-gcc-\d")
        self.assertIn("Debug", options["variants"])
        self.assertIn("primary", options["targets"])
        self.assertIn("helper", options["targets"])

    def test_project_kit_catalog_is_recreated_and_customizable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / ".crates" / "custom" / "src"
            source.mkdir(parents=True)
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(custom LANGUAGES CXX)\n"
            )

            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                first = get_project_snapshot()
                catalog_path = (
                    root / ".crates" / "custom" / "crate" / "kits.json"
                )
                catalog = json.loads(catalog_path.read_text())
                catalog["kits"] = [{
                    "name": "custom-linux",
                    "c_compiler": os.environ.get("CC", "/usr/bin/gcc"),
                    "cxx_compiler": os.environ.get("CXX", "/usr/bin/g++"),
                    "command_prefix": [],
                }]
                catalog_path.write_text(json.dumps(catalog))
                second = get_project_snapshot()

        self.assertRegex(first.projects[0].kits[0], r"^linux-gcc-\d")
        self.assertEqual(second.projects[0].kits, ["custom-linux"])

    def test_project_creation_uses_symlink_and_local_crate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            marker = source / "keep.txt"
            marker.write_text("keep")
            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                created = self.client.post(
                    "/api/projects",
                    json={
                        "name": "new-project",
                        "source_directory": str(source),
                    },
                )
                duplicate = self.client.post(
                    "/api/projects",
                    json={
                        "name": "new-project",
                        "source_directory": str(source),
                    },
                )
                project_root = root / "new-project"
                storage_root = root / ".crates" / "new-project"

                self.assertEqual(created.status_code, 201)
                self.assertEqual(duplicate.status_code, 409)
                self.assertTrue((project_root / "src").is_symlink())
                self.assertEqual((project_root / "src").readlink(), source.resolve())
                self.assertTrue((project_root / ".crate").is_symlink())
                self.assertEqual(
                    (project_root / ".crate").resolve(),
                    storage_root.resolve(),
                )
                self.assertTrue(storage_root.is_dir())
                for name in ("build", "logs"):
                    self.assertTrue((storage_root / name).is_dir())
                self.assertTrue((storage_root / "kits.json").is_file())
                self.assertTrue((storage_root / "pipelines").is_symlink())
                self.assertEqual((storage_root / "pipelines").resolve(), source / ".crates" / "pipelines")
                self.assertFalse((storage_root / "conf").exists())
                self.assertTrue((storage_root / "history.json").is_file())
                config = json.loads(
                    (root / ".crates" / "buildcrate_config.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    config["projects"],
                    [{
                        "name": "new-project",
                        "crate_directory": "/crates/new-project",
                        "source_directory": str(source.resolve()),
                    }],
                )
                self.assertEqual(
                    created.json()["source_directory"],
                    str(project_root / "src"),
                )
                self.assertEqual(
                    created.json()["output_directory"],
                    str(storage_root / "build"),
                )
                self.assertEqual(
                    self.client.get("/api/projects").json()["projects_root"],
                    str(root.resolve()),
                )

                removed = self.client.delete("/api/projects/new-project")
                missing = self.client.delete("/api/projects/new-project")

            self.assertEqual(removed.status_code, 204)
            self.assertEqual(missing.status_code, 404)
            self.assertFalse(project_root.exists())
            self.assertFalse(storage_root.exists())
            self.assertEqual(marker.read_text(), "keep")

    def test_project_creation_requires_existing_source_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                missing_source = self.client.post(
                    "/api/projects",
                    json={
                        "name": "invalid",
                        "source_directory": str(root / "missing"),
                    },
                )
                omitted_source = self.client.post(
                    "/api/projects",
                    json={"name": "invalid"},
                )
            self.assertEqual(missing_source.status_code, 400)
            self.assertIn(
                "source directory does not exist",
                missing_source.json()["detail"],
            )
            self.assertEqual(omitted_source.status_code, 422)
            self.assertFalse((root / ".crates" / "invalid").exists())

    def test_broken_project_source_can_be_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original_source = root / "original-source"
            replacement_source = root / "replacement-source"
            original_source.mkdir()
            replacement_source.mkdir()
            (replacement_source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\n"
                "project(repaired LANGUAGES CXX)\n"
            )

            with patch.dict(
                os.environ,
                {"BUILDCRATE_PROJECTS_ROOT": str(root)},
            ):
                created = self.client.post(
                    "/api/projects",
                    json={
                        "name": "repair-me",
                        "source_directory": str(original_source),
                    },
                )
                self.assertEqual(created.status_code, 201)
                (original_source / ".crates" / "pipelines" / "old.json").write_text("old")
                (replacement_source / ".crates" / "pipelines").mkdir(parents=True)
                (replacement_source / ".crates" / "pipelines" / "new.json").write_text("new")
                original_source.rename(root / "missing-source")

                broken = self.client.get("/api/projects").json()["projects"][0]
                dashboard = self.client.get("/dashboard/").text
                invalid_repair = self.client.patch(
                    "/api/projects/repair-me/source",
                    json={"source_directory": str(root / "missing")},
                )
                after_invalid_repair = self.client.get(
                    "/api/projects"
                ).json()["projects"][0]
                repaired = self.client.patch(
                    "/api/projects/repair-me/source",
                    json={"source_directory": str(replacement_source)},
                )

            self.assertFalse(broken["source_available"])
            self.assertEqual(
                broken["source_target"],
                str(original_source.resolve()),
            )
            self.assertIn("Source link is broken.", dashboard)
            self.assertIn("repair-project-source", dashboard)
            self.assertEqual(invalid_repair.status_code, 400)
            self.assertFalse(after_invalid_repair["source_available"])
            self.assertEqual(
                after_invalid_repair["source_target"],
                broken["source_target"],
            )
            self.assertEqual(repaired.status_code, 200)
            self.assertTrue(repaired.json()["source_available"])
            self.assertEqual(
                repaired.json()["source_target"],
                str(replacement_source.resolve()),
            )
            self.assertTrue(repaired.json()["buildable"])
            self.assertEqual(
                (root / ".crates" / "repair-me" / "pipelines").resolve(),
                replacement_source / ".crates" / "pipelines",
            )
            self.assertEqual((root / "missing-source" / ".crates" / "pipelines" / "old.json").read_text(), "old")
            self.assertEqual((root / ".crates" / "repair-me" / "pipelines" / "new.json").read_text(), "new")

    def test_source_change_with_pipeline_conflict_keeps_existing_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            replacement = root / "replacement"
            source.mkdir()
            (replacement / ".crates").mkdir(parents=True)
            (replacement / ".crates" / "pipelines").write_text("not a directory")
            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                created = self.client.post(
                    "/api/projects",
                    json={"name": "example", "source_directory": str(source)},
                )
                self.assertEqual(created.status_code, 201)
                response = self.client.patch(
                    "/api/projects/example/source",
                    json={"source_directory": str(replacement)},
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual((root / "example" / "src").resolve(), source)
            self.assertEqual(
                (root / ".crates" / "example" / "pipelines").resolve(),
                source / ".crates" / "pipelines",
            )
            self.assertFalse(list((root / "example").glob(".src-*")))

    def test_directory_listing_endpoint_returns_child_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "source").mkdir()
            (root / "file.txt").write_text("not a directory")

            response = self.client.get(
                "/api/directories",
                params={"path": str(root)},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["path"], str(root.resolve()))
        self.assertEqual(
            response.json()["entries"],
            [{"name": "source", "path": str((root / "source").resolve())}],
        )

    def test_output_listing_endpoint_rejects_escape(self) -> None:
        missing = self.client.get(
            "/api/projects/example/outputs",
            params={"path": "../.."},
        )
        self.assertEqual(missing.status_code, 404)

    def test_output_file_download_is_confined_to_build_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / ".crates" / "example"
            (project / "src").mkdir(parents=True)
            build = project / "crate" / "build" / "linux" / "Debug"
            build.mkdir(parents=True)
            executable = build / "example"
            executable.write_bytes(b"binary output")
            executable.chmod(0o751)
            secret = root / "outside"
            secret.write_text("outside")
            (build / "escape").symlink_to(secret)
            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                url = "/api/projects/example/outputs/file"
                response = self.client.get(url, params={"path": "linux/Debug/example"})
                escape = self.client.get(url, params={"path": "linux/Debug/escape"})
                traversal = self.client.get(url, params={"path": "../../../../outside"})
                directory_response = self.client.get(url, params={"path": "linux/Debug"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"binary output")
            self.assertEqual(response.headers["x-buildcrate-mode"], str(0o751))
            self.assertEqual(escape.status_code, 404)
            self.assertEqual(traversal.status_code, 404)
            self.assertEqual(directory_response.status_code, 404)

    def test_output_archive_downloads_a_folder_and_ignores_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "example"
            crate = root / ".crates" / "example"
            build = crate / "build"
            output = build / "linux" / "Debug"
            output.mkdir(parents=True)
            project.mkdir()
            (project / ".crate").symlink_to(crate, target_is_directory=True)
            (output / "example").write_bytes(b"binary output")
            (output / "assets").mkdir()
            (output / "assets" / "empty.txt").write_bytes(b"")
            secret = root / "outside"
            secret.write_text("outside")
            (output / "escape").symlink_to(secret)
            (output / "linked-directory").symlink_to(root, target_is_directory=True)

            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                response = self.client.get(
                    "/api/projects/example/outputs/zip",
                    params={"path": "linux/Debug"},
                )
                root_archive = self.client.get(
                    "/api/projects/example/outputs/zip",
                )
                traversal = self.client.get(
                    "/api/projects/example/outputs/zip",
                    params={"path": "../../../../outside"},
                )
                file_path = self.client.get(
                    "/api/projects/example/outputs/zip",
                    params={"path": "linux/Debug/example"},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "application/zip")
            self.assertIn(
                'filename="Debug.zip"',
                response.headers["content-disposition"],
            )
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                self.assertEqual(
                    set(archive.namelist()),
                    {"Debug/", "Debug/assets/", "Debug/assets/empty.txt", "Debug/example"},
                )
                self.assertEqual(archive.read("Debug/example"), b"binary output")
            self.assertEqual(root_archive.status_code, 200)
            self.assertIn(
                'filename="example.zip"',
                root_archive.headers["content-disposition"],
            )
            with zipfile.ZipFile(io.BytesIO(root_archive.content)) as archive:
                self.assertIn("example/linux/Debug/example", archive.namelist())
                self.assertNotIn("example/linux/Debug/escape", archive.namelist())
            self.assertEqual(traversal.status_code, 404)
            self.assertEqual(file_path.status_code, 404)

    def test_output_browser_guards_folder_archive_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build = root / ".crates" / "example" / "crate" / "build"
            (build / "linux").mkdir(parents=True)
            with patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(root)}):
                response = self.client.get(
                    "/dashboard/projects/example/outputs",
                )

            self.assertEqual(response.status_code, 200)
            self.assertIn('href="/api/projects/example/outputs/zip?path="', response.text)
            self.assertIn(
                'href="/api/projects/example/outputs/zip?path=linux"',
                response.text,
            )
            self.assertEqual(response.text.count('class="zip-download"'), 2)
            self.assertIn("window.confirm", response.text)
            self.assertIn(
                "Large folders may take time and use significant disk space and bandwidth.",
                response.text,
            )
