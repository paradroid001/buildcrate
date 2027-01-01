import json
import os
import shutil
import sys
import tempfile
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from fastapi.testclient import TestClient

from .main import app
from .build_queue import get_build_queue
from .pipelines import _runs, _runs_lock, save_pipeline, PipelineDefinition
from .projects import get_crates_root


class PipelineTests(TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pipeline test ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "example" / "src"
        self.source.mkdir(parents=True)
        self.crate = self.root / "example" / "crate"
        self.crate.mkdir(parents=True)
        self.config = self.source / ".crates" / "pipelines"
        self.config.mkdir(parents=True)
        environment = patch.dict(os.environ, {"BUILDCRATE_PROJECTS_ROOT": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        self.client = TestClient(app)
        self.base = "/api/projects/example"

    def write_pipeline(self, name: str, stages: list[dict]) -> None:
        (self.config / f"{name}.json").write_text(json.dumps({"stages": stages}))

    def test_legacy_configuration_is_migrated_without_overwriting(self) -> None:
        legacy = self.crate / "conf"
        (legacy / "pipelines").mkdir(parents=True)
        kits = '{"kits": [{"name": "custom"}]}'
        definition = {"stages": [{"name": "Check", "command": ["echo", "ok"]}]}
        (legacy / "kits.json").write_text(kits)
        (legacy / "pipelines" / "ci.json").write_text(json.dumps(definition))

        response = self.client.get(f"{self.base}/pipelines")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), ["ci"])
        self.assertEqual((self.crate / "kits.json").read_text(), kits)
        self.assertEqual(json.loads((self.config / "ci.json").read_text()), definition)
        self.assertTrue((self.crate / "pipelines").is_symlink())
        self.assertEqual((self.crate / "pipelines").resolve(), self.config)
        self.assertFalse(legacy.exists())

    def test_legacy_migration_conflict_preserves_both_files(self) -> None:
        legacy = self.crate / "conf" / "pipelines"
        legacy.mkdir(parents=True)
        (legacy / "ci.json").write_text("old")
        (self.config / "ci.json").write_text("new")
        response = self.client.get(f"{self.base}/pipelines")
        self.assertEqual(response.status_code, 400)
        self.assertIn("migration destination", response.json()["detail"])
        self.assertEqual((legacy / "ci.json").read_text(), "old")
        self.assertEqual((self.config / "ci.json").read_text(), "new")

    def test_legacy_kit_conflict_preserves_both_catalogs(self) -> None:
        legacy = self.crate / "conf"
        legacy.mkdir()
        (legacy / "kits.json").write_text("old")
        (self.crate / "kits.json").write_text("new")
        response = self.client.get(f"{self.base}/pipelines")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Both old and new kit catalogs exist", response.json()["detail"])
        self.assertEqual((legacy / "kits.json").read_text(), "old")
        self.assertEqual((self.crate / "kits.json").read_text(), "new")

    def test_builds_and_pipelines_share_fifo_queue(self) -> None:
        order = self.source / "order.txt"
        release = self.source / "release"
        (self.source / "Makefile").write_text("all:\n\t@echo build >> order.txt\n")
        self.write_pipeline("hold", [{
            "name": "hold",
            "command": [sys.executable, "-c",
                        "import pathlib,sys,time; "
                        "p=pathlib.Path(sys.argv[1]); "
                        "open(sys.argv[2], 'a').write('first-start\\n'); "
                        "\nwhile not p.exists(): time.sleep(0.02)\n"
                        "open(sys.argv[2], 'a').write('first-end\\n')",
                        str(release), str(order)],
        }])
        self.write_pipeline("last", [{
            "name": "last", "command": [
                sys.executable, "-c",
                "import sys; open(sys.argv[1], 'a').write('last\\n')", str(order),
            ],
        }])
        kit = self.client.get("/api/projects").json()["projects"][0]["kits"][0]
        other_client = TestClient(app)
        first = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "hold"})
        self.assertEqual(first.status_code, 202, first.text)
        try:
            self.wait_for(lambda: order.exists())
            build = other_client.post(
                f"{self.base}/build",
                json={"kit": kit, "variant": "Debug", "target": "all"},
            )
            last = other_client.post(f"{self.base}/pipeline-runs", json={"pipeline": "last"})
            self.assertEqual(build.status_code, 202, build.text)
            self.assertEqual(last.status_code, 202, last.text)
            ids = [first.json()["id"], build.json()["id"], last.json()["id"]]
            queue = self.client.get("/api/queue").json()
            self.assertEqual([entry["id"] for entry in queue], ids)
            self.assertEqual([entry["status"] for entry in queue], ["running", "queued", "queued"])
            self.assertEqual(self.client.get(f"/api/logs/{ids[1]}").json()["status"], "queued")
            self.assertEqual(self.client.get(f"{self.base}/pipeline-runs/{ids[2]}").json()["status"], "queued")
            self.assertEqual(order.read_text().splitlines(), ["first-start"])
        finally:
            release.touch()
        self.wait_for(lambda: (
            entries if (entries := self.client.get("/api/queue").json())
            and all(entry["status"] == "succeeded" for entry in entries) else None
        ))
        self.assertEqual(order.read_text().splitlines(), ["first-start", "first-end", "build", "last"])
        history = self.client.get("/api/queue").json()
        self.assertEqual([entry["id"] for entry in history], list(reversed(ids)))
        self.assertTrue(all(entry["started_at"] and entry["finished_at"] for entry in history))

    def test_pipeline_remains_active_until_queue_history_is_saved(self) -> None:
        self.write_pipeline("quick", [{
            "name": "quick", "command": [sys.executable, "-c", "pass"],
        }])
        queue = get_build_queue(get_crates_root())
        original_update = queue._update
        saving = threading.Event()
        release = threading.Event()

        def delayed_update(job_id, status, error=None):
            if status == "succeeded":
                saving.set()
                release.wait(5)
            original_update(job_id, status, error)

        with patch.object(queue, "_update", side_effect=delayed_update):
            run = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "quick"}).json()
            try:
                self.assertTrue(saving.wait(5))
                current = self.client.get(f"{self.base}/pipeline-runs/{run['id']}").json()
                self.assertEqual(current["status"], "running")
                self.assertIsNone(current["finished_at"])
            finally:
                release.set()
            completed = self.wait_for(lambda: (
                current if (current := self.client.get(f"{self.base}/pipeline-runs/{run['id']}").json())["finished_at"] else None
            ))
        self.assertEqual(completed["status"], "succeeded")

    def wait_for(self, predicate):
        for _ in range(200):
            result = predicate()
            if result:
                return result
            time.sleep(0.025)
        self.fail("Timed out waiting for pipeline")

    def test_pipeline_controls_show_shared_build_selection_when_available(self) -> None:
        page = self.client.get("/dashboard/projects/example").text
        self.assertNotIn('class="pipeline-kit"', page)
        self.assertNotIn('class="pipeline-variant"', page)

        (self.source / "CMakeLists.txt").touch()
        (self.crate / "kits.json").write_text(json.dumps({
            "kits": [{"name": "custom-GCC", "c_compiler": sys.executable}]
        }))
        page = self.client.get("/dashboard/projects/example").text
        pipeline_section = page.split("<h2>Pipelines</h2>", 1)[1].split("<h2>Build</h2>", 1)[0]
        self.assertIn('class="pipeline-kit"', pipeline_section)
        self.assertIn('class="pipeline-variant"', pipeline_section)
        self.assertIn('class="pipeline-suggestion"', pipeline_section)
        self.assertIn('class="pipeline-add-suggestion"', pipeline_section)
        self.assertIn('class="stage-command"', pipeline_section)
        self.assertIn('<option value="custom-GCC">custom-GCC</option>', pipeline_section)
        build_section = page.split("<h2>Build</h2>", 1)[1]
        self.assertIn('<option value="custom-GCC">custom-GCC</option>', build_section)
        self.assertIn('value="Debug"', pipeline_section)
        self.assertIn("changing either selection updates both", pipeline_section)

    def test_pipeline_icon_controls_have_accessible_names(self) -> None:
        class ControlsParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.controls = {}

            def handle_starttag(self, tag, attrs):
                attributes = dict(attrs)
                if tag == "button" and "pipeline-icon" in attributes.get("class", "").split():
                    self.controls[attributes["aria-label"]] = attributes

        parser = ControlsParser()
        parser.feed(self.client.get("/dashboard/projects/example").text)
        self.assertEqual(set(parser.controls), {
            "Edit pipeline", "Clone pipeline", "Run pipeline", "New pipeline",
            "Refresh pipelines and runs", "Pipeline syntax and options",
        })
        for name, control in parser.controls.items():
            self.assertEqual(control["title"], name)
            self.assertEqual(control["type"], "button")
        self.assertIn("disabled", parser.controls["Edit pipeline"])
        self.assertIn("disabled", parser.controls["Clone pipeline"])
        self.assertIn("disabled", parser.controls["Run pipeline"])
        reference = parser.controls["Pipeline syntax and options"]
        self.assertEqual(reference["aria-controls"], "pipeline-reference")
        self.assertEqual(reference["aria-expanded"], "false")

    def test_pipeline_suggestions_reuse_selected_cmake_kit_and_target(self) -> None:
        (self.source / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.25)\n")
        (self.crate / "kits.json").write_text(json.dumps({
            "kits": [{
                "name": "emscripten",
                "cmake_system_name": "Emscripten",
                "command_prefix": ["/usr/bin/echo"],
            }]
        }))

        response = self.client.get(
            f"{self.base}/pipeline-suggestions",
            params={"kit": "emscripten", "variant": "Release", "target": "TestGame"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        suggestions = {item["kind"]: item for item in response.json()}
        self.assertEqual(set(suggestions), {"configure", "build", "test"})
        self.assertEqual(suggestions["configure"]["command"], [
            "/usr/bin/echo", "cmake", "-S", "${BUILDCRATE_SOURCE_DIR}",
            "-B", "${BUILDCRATE_BUILD_DIR}", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_INSTALL_PREFIX=${BUILDCRATE_BUILD_DIR}",
            "-DCMAKE_SYSTEM_NAME=Emscripten",
        ])
        self.assertEqual(suggestions["build"]["command"], [
            "cmake", "--build", "${BUILDCRATE_BUILD_DIR}", "--parallel",
            "--target", "TestGame",
        ])
        self.assertEqual(suggestions["test"]["command"], [
            "ctest", "--test-dir", "${BUILDCRATE_BUILD_DIR}",
            "--output-on-failure", "--output-junit", "${BUILDCRATE_RUN_DIR}/tests.xml",
        ])
        self.assertEqual(suggestions["test"]["progress"], "ctest")
        self.assertEqual(
            suggestions["test"]["junit_report"],
            "${BUILDCRATE_RUN_DIR}/tests.xml",
        )

        invalid = self.client.get(
            f"{self.base}/pipeline-suggestions",
            params={"kit": "emscripten", "variant": "Invalid", "target": "TestGame"},
        )
        self.assertEqual(invalid.status_code, 400)

    def test_live_output_failure_and_persisted_stages(self) -> None:
        release = self.source / "release"
        script = (
            "import os, pathlib, time; "
            "print('live output', flush=True); "
            "p = pathlib.Path(os.environ['BUILDCRATE_SOURCE_DIR']) / 'release'; "
            "exec('while not p.exists():\\n time.sleep(0.02)')"
        )
        self.write_pipeline("checks", [
            {"name": "Prepare", "command": [sys.executable, "-c", script]},
            {"name": "Test", "command": [sys.executable, "-c", "import sys; print('failed'); sys.exit(7)"]},
            {"name": "Package", "command": [sys.executable, "-c", "print('not run')"]},
        ])
        self.assertEqual(self.client.get(f"{self.base}/pipelines").json(), ["checks"])
        response = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "checks"})
        self.assertEqual(response.status_code, 202, response.text)
        run_id = response.json()["id"]
        url = f"{self.base}/pipeline-runs/{run_id}"
        try:
            log = self.wait_for(lambda: (
                data if "live output" in (data := self.client.get(f"{url}/stages/0/log").json())["log"]
                else None
            ))
            self.assertEqual(self.client.get(url).json()["stages"][0]["status"], "running")
            self.assertEqual(self.client.get(f"{url}/stages/0/log", params={"offset": log["next_offset"]}).json()["log"], "")
        finally:
            release.touch()
        run = self.wait_for(lambda: (
            data if (data := self.client.get(url).json())["finished_at"] else None
        ))
        self.assertEqual(run["status"], "failed")
        self.assertEqual([stage["status"] for stage in run["stages"]], ["succeeded", "failed", "skipped"])
        self.assertEqual(run["stages"][1]["return_code"], 7)
        self.assertIn("failed", self.client.get(f"{url}/stages/1/log").json()["log"])
        self.assertEqual(self.client.get(f"{url}/stages/2/log").json()["log"], "")
        with _runs_lock:
            _runs.pop(run_id)
        self.assertEqual(self.client.get(url).json(), run)
        self.assertEqual(self.client.get(f"{self.base}/pipeline-runs").json()[0]["id"], run_id)
        metadata = self.crate / "logs" / "pipelines" / run_id / "run.json"
        interrupted = json.loads(metadata.read_text())
        interrupted["status"] = "running"
        interrupted["stages"][1]["status"] = "running"
        interrupted["stages"][2]["status"] = "pending"
        metadata.write_text(json.dumps(interrupted))
        recovered = self.client.get(url).json()
        self.assertEqual(recovered["status"], "interrupted")
        self.assertEqual([stage["status"] for stage in recovered["stages"]], ["succeeded", "interrupted", "skipped"])

    def test_success_and_invalid_definitions(self) -> None:
        self.write_pipeline("success", [{"name": "Build", "command": [sys.executable, "-c", "print('done')"]}])
        self.write_pipeline("invalid", [{"name": "No command", "command": []}])
        bad = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "invalid"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("Invalid pipeline", bad.json()["detail"])
        self.assertEqual(self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "../invalid"}).status_code, 400)
        self.assertEqual(self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "missing"}).status_code, 404)
        response = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "success"})
        run_id = response.json()["id"]
        url = f"{self.base}/pipeline-runs/{run_id}"
        run = self.wait_for(lambda: (
            data if (data := self.client.get(url).json())["finished_at"] else None
        ))
        self.assertEqual(run["status"], "succeeded")
        self.assertIn("done", self.client.get(f"{url}/stages/0/log").json()["log"])
        self.assertEqual(self.client.get(f"{url}/stages/1/log").status_code, 404)
        self.assertIn("pipeline-select", self.client.get("/dashboard/projects/example").text)
        log_path = self.crate / "logs" / "pipelines" / run_id / "0.log"
        log_path.write_bytes(b"a" * 65535 + "€".encode())
        first = self.client.get(f"{url}/stages/0/log").json()
        second = self.client.get(f"{url}/stages/0/log", params={"offset": first["next_offset"]}).json()
        self.assertEqual(first["next_offset"], 65535)
        self.assertEqual(second["log"], "€")

    def test_build_history_merges_completed_pipeline_runs_and_stage_reports(self) -> None:
        history = {
            "project": "example",
            "builds": [{
                "id": "build", "kit": "custom", "variant": "Debug", "target": "all",
                "run_tests": False, "status": "succeeded", "return_code": 0,
                "started_at": "2026-01-02T00:00:00Z",
                "finished_at": "2026-01-02T00:00:02Z", "duration_seconds": 2,
            }],
        }
        (self.crate / "history.json").write_text(json.dumps(history))
        runs_dir = self.crate / "logs" / "pipelines"
        def save_run(run_id, **changes):
            run = {
                "id": run_id, "project": "example", "pipeline": "CI",
                "status": "failed", "created_at": "2026-01-01T00:00:00Z",
                "finished_at": "2026-01-01T00:00:10Z",
                "stages": [
                    {"name": "First", "status": "succeeded", "return_code": 0,
                     "tests": {"total": 2, "passed": 2, "failed": 0, "skipped": 0, "duration": 1}},
                    {"name": "Second", "status": "failed", "return_code": 7,
                     "tests": {"total": 3, "passed": 1, "failed": 1, "skipped": 1, "duration": 2}},
                ],
            }
            run.update(changes)
            directory = runs_dir / run_id
            directory.mkdir(parents=True)
            (directory / "run.json").write_text(json.dumps(run))

        old_id = "00000000-0000-0000-0000-000000000001"
        pending_id = "00000000-0000-0000-0000-000000000002"
        save_run(old_id)
        save_run(pending_id, status="running", finished_at=None)
        response = self.client.get(f"{self.base}/history")
        self.assertEqual(response.status_code, 200, response.text)
        entries = response.json()["builds"]
        self.assertEqual([entry["id"] for entry in entries], [old_id, "build"])
        pipeline = entries[0]
        self.assertEqual((pipeline["kind"], pipeline["pipeline"], pipeline["kit"]),
                         ("pipeline", "CI", "Unspecified"))
        self.assertEqual((pipeline["status"], pipeline["return_code"], pipeline["duration_seconds"]),
                         ("failed", 7, 10))
        self.assertEqual(pipeline["tests"],
                         {"total": 5, "passed": 3, "failed": 1, "skipped": 1, "duration": 3})
        self.assertEqual(entries[1]["kind"], "build")
        self.assertEqual(json.loads((self.crate / "history.json").read_text()), history)

    def test_create_edit_and_run_pipeline(self) -> None:
        url = f"{self.base}/pipelines/ci"
        initial = {"stages": [{"name": "First", "command": [sys.executable, "-c", "print('first')"]}]}
        response = self.client.post(url, json=initial)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.client.get(url).json(), initial)
        self.assertEqual(json.loads((self.config / "ci.json").read_text()), initial)
        self.assertEqual((self.crate / "pipelines").resolve(), self.config)
        self.assertEqual(self.client.post(url, json=initial).status_code, 409)

        updated = {"stages": [
            {"name": "Second", "command": [sys.executable, "-c", "print('second')"]},
            initial["stages"][0],
        ]}
        self.assertEqual(self.client.put(url, json=updated).status_code, 200)
        self.assertEqual(self.client.get(url).json(), updated)
        run = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "ci"})
        self.assertEqual(run.status_code, 202, run.text)
        run_url = f"{self.base}/pipeline-runs/{run.json()['id']}"
        result = self.wait_for(lambda: (
            data if (data := self.client.get(run_url).json())["finished_at"] else None
        ))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual([stage["name"] for stage in result["stages"]], ["Second", "First"])
        self.assertIn("second", self.client.get(f"{run_url}/stages/0/log").json()["log"])
        self.assertEqual(self.client.put(f"{self.base}/pipelines/missing", json=initial).status_code, 404)

    @skipUnless(shutil.which("ctest"), "CTest is required")
    def test_ctest_live_progress_and_final_junit_results(self) -> None:
        release = self.source / "release"
        script = self.source / "wait.py"
        script.write_text(
            "import pathlib, sys, time\n"
            "while not pathlib.Path(sys.argv[1]).exists():\n"
            "    time.sleep(0.02)\n"
        )
        (self.source / "CTestTestfile.cmake").write_text(
            f'add_test(pass "{sys.executable}" "-c" "pass")\n'
            f'add_test(wait "{sys.executable}" "{script}" "{release}")\n'
            f'add_test(skip "{sys.executable}" "-c" "exit(77)")\n'
            'set_tests_properties(skip PROPERTIES SKIP_RETURN_CODE 77)\n'
            f'add_test(fail "{sys.executable}" "-c" "exit(1)")\n'
        )
        definition = {"stages": [{
            "name": "Test",
            "command": ["ctest", "--test-dir", "${BUILDCRATE_SOURCE_DIR}",
                        "--output-junit", "${BUILDCRATE_RUN_DIR}/results.xml"],
            "progress": "ctest",
            "junit_report": "${BUILDCRATE_RUN_DIR}/results.xml",
        }]}
        url = f"{self.base}/pipelines/ctest"
        self.assertEqual(self.client.post(url, json=definition).status_code, 201)
        self.assertEqual(self.client.get(url).json(), definition)
        response = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "ctest"})
        self.assertEqual(response.status_code, 202, response.text)
        run_id = response.json()["id"]
        run_url = f"{self.base}/pipeline-runs/{run_id}"
        try:
            run = self.wait_for(lambda: (
                data if (data := self.client.get(run_url).json())["stages"][0]["progress"] else None
            ))
            self.assertEqual(run["status"], "running")
            self.assertEqual(run["stages"][0]["progress"], {"completed": 1, "total": 4})
            self.assertIsNone(run["stages"][0]["tests"])
            metadata = self.crate / "logs" / "pipelines" / run_id / "run.json"
            self.assertEqual(json.loads(metadata.read_text())["stages"][0]["progress"], {"completed": 1, "total": 4})
        finally:
            release.touch()
        run = self.wait_for(lambda: (
            data if (data := self.client.get(run_url).json())["finished_at"] else None
        ))
        stage = run["stages"][0]
        self.assertEqual(stage["status"], "failed")
        self.assertEqual(stage["progress"], {"completed": 4, "total": 4})
        self.assertEqual(
            {key: stage["tests"][key] for key in ("total", "passed", "failed", "skipped")},
            {"total": 4, "passed": 2, "failed": 1, "skipped": 1},
        )
        self.assertIsNone(stage["report_error"])
        with _runs_lock:
            _runs.pop(run_id)
        self.assertEqual(self.client.get(run_url).json(), run)

    def test_ctest_interpreter_incomplete_output_and_report_error(self) -> None:
        release = self.source / "release"
        script = (
            "import pathlib, sys, time; "
            "sys.stdout.write('1/2 Test #2: name ... Passed'); sys.stdout.flush(); "
            "exec('while not pathlib.Path(sys.argv[1]).exists():\\n time.sleep(0.02)'); "
            "print(' 0.1 sec', flush=True); "
            "print('not a test result 9/9 Test #1:', flush=True)"
        )
        self.write_pipeline("incomplete", [{
            "name": "Test", "command": [sys.executable, "-c", script, str(release)],
            "progress": "ctest", "junit_report": "${BUILDCRATE_RUN_DIR}/missing.xml",
        }])
        response = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "incomplete"})
        run_url = f"{self.base}/pipeline-runs/{response.json()['id']}"
        try:
            self.wait_for(lambda: (
                data if "Passed" in (data := self.client.get(f"{run_url}/stages/0/log").json())["log"] else None
            ))
            self.assertIsNone(self.client.get(run_url).json()["stages"][0]["progress"])
        finally:
            release.touch()
        run = self.wait_for(lambda: (
            data if (data := self.client.get(run_url).json())["finished_at"] else None
        ))
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["stages"][0]["progress"], {"completed": 1, "total": 2})
        self.assertIn("Could not read JUnit report", run["stages"][0]["report_error"])
        self.assertIsNone(run["stages"][0]["tests"])

    def test_ctest_parallel_order_and_default_interpreter(self) -> None:
        script = (
            "print('x' * 140000); "
            "print('1/2 Test #8: first ... Passed'); "
            "print('2/2 Test #1: second ... Failed')"
        )
        self.write_pipeline("parallel", [
            {"name": "Interpreted", "command": [sys.executable, "-c", script], "progress": "ctest"},
            {"name": "Default", "command": [sys.executable, "-c", script]},
            {
                "name": "Command header",
                "command": [sys.executable, "-c", 'x = """\n1/2 Test #2: not output\n"""\nprint("done")'],
                "progress": "ctest",
            },
        ])
        response = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "parallel"})
        run_url = f"{self.base}/pipeline-runs/{response.json()['id']}"
        run = self.wait_for(lambda: (
            data if (data := self.client.get(run_url).json())["finished_at"] else None
        ))
        self.assertEqual(run["stages"][0]["progress"], {"completed": 2, "total": 2})
        self.assertIsNone(run["stages"][1]["progress"])
        self.assertIsNone(run["stages"][2]["progress"])

    def test_pipeline_variables_use_selected_kit_and_run_paths(self) -> None:
        (self.source / "CMakeLists.txt").touch()
        (self.crate / "kits.json").write_text(json.dumps({
            "kits": [{"name": "custom", "c_compiler": sys.executable, "cxx_compiler": sys.executable}]
        }))
        script = (
            "import json, os, sys; "
            "print(json.dumps({'args': sys.argv[1:], "
            "'env': {k: v for k, v in os.environ.items() if k.startswith('BUILDCRATE_')}}))"
        )
        self.write_pipeline("variables", [
            {
                "name": "Check variables",
                "command": [
                    "${BUILDCRATE_C_COMPILER}", "-c", script,
                    "--build=${BUILDCRATE_BUILD_DIR}", "${BUILDCRATE_RUN_DIR}/test results.xml",
                    "${BUILDCRATE_STAGE_LOG}", "${BUILDCRATE_UNKNOWN}",
                ],
            },
            {
                "name": "Another stage",
                "command": [sys.executable, "-c", "import sys; print('|'.join(sys.argv[1:]))",
                            "${BUILDCRATE_STAGE_INDEX}", "${BUILDCRATE_STAGE_NAME}", "${BUILDCRATE_STAGE_LOG}"],
            },
        ])
        response = self.client.post(f"{self.base}/pipeline-runs", json={
            "pipeline": "variables", "kit": "custom", "variant": "Debug",
        })
        self.assertEqual(response.status_code, 202, response.text)
        run_id = response.json()["id"]
        url = f"{self.base}/pipeline-runs/{run_id}"
        run = self.wait_for(lambda: (
            data if (data := self.client.get(url).json())["finished_at"] else None
        ))
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual((run["kit"], run["variant"]), ("custom", "Debug"))
        with _runs_lock:
            _runs.pop(run_id)
        history_entry = self.client.get(f"{self.base}/history").json()["builds"][0]
        self.assertEqual((history_entry["id"], history_entry["kit"], history_entry["variant"]),
                         (run_id, "custom", "Debug"))
        log = self.client.get(f"{url}/stages/0/log").json()["log"]
        result = json.loads(log.splitlines()[-1])
        run_dir = self.crate / "logs" / "pipelines" / run_id
        self.assertEqual(result["args"], [
            f"--build={self.crate / 'build' / 'custom' / 'Debug'}",
            str(run_dir / "test results.xml"), str(run_dir / "0.log"), "${BUILDCRATE_UNKNOWN}",
        ])
        for key, value in {
            "BUILDCRATE_SOURCE_DIR": str(self.source),
            "BUILDCRATE_CRATE_DIR": str(self.crate),
            "BUILDCRATE_OUTPUT_DIR": str(self.crate / "build"),
            "BUILDCRATE_PROJECT": "example",
            "BUILDCRATE_PIPELINE": "variables",
            "BUILDCRATE_RUN_ID": run_id,
            "BUILDCRATE_RUN_DIR": str(run_dir),
            "BUILDCRATE_LOG_DIR": str(self.crate / "logs"),
            "BUILDCRATE_STAGE_INDEX": "0",
            "BUILDCRATE_STAGE_NAME": "Check variables",
            "BUILDCRATE_STAGE_LOG": str(run_dir / "0.log"),
            "BUILDCRATE_KIT": "custom",
            "BUILDCRATE_VARIANT": "Debug",
            "BUILDCRATE_BUILD_DIR": str(self.crate / "build" / "custom" / "Debug"),
            "BUILDCRATE_C_COMPILER": sys.executable,
            "BUILDCRATE_CXX_COMPILER": sys.executable,
        }.items():
            self.assertEqual(result["env"][key], value)
        next_log = self.client.get(f"{url}/stages/1/log").json()["log"]
        self.assertIn(f"1|Another stage|{run_dir / '1.log'}", next_log)
        invalid_variant = self.client.post(f"{self.base}/pipeline-runs", json={
            "pipeline": "variables", "kit": "custom", "variant": "../Debug",
        })
        self.assertEqual(invalid_variant.status_code, 400)

    def test_unavailable_variables_fail_and_invalid_selection_is_rejected(self) -> None:
        self.write_pipeline("variables", [
            {"name": "Compiler", "command": ["${BUILDCRATE_C_COMPILER}", "--version"]},
            {"name": "Not run", "command": [sys.executable]},
        ])
        for selection in ({"kit": "custom"}, {"kit": "missing", "variant": "Debug"}):
            response = self.client.post(f"{self.base}/pipeline-runs", json={
                "pipeline": "variables", **selection,
            })
            self.assertEqual(response.status_code, 400, response.text)
        with patch.dict(os.environ, {"BUILDCRATE_C_COMPILER": sys.executable}):
            response = self.client.post(f"{self.base}/pipeline-runs", json={"pipeline": "variables"})
            self.assertEqual(response.status_code, 202, response.text)
            url = f"{self.base}/pipeline-runs/{response.json()['id']}"
            run = self.wait_for(lambda: (
                data if (data := self.client.get(url).json())["finished_at"] else None
            ))
        self.assertEqual(run["status"], "failed")
        self.assertEqual([stage["status"] for stage in run["stages"]], ["failed", "skipped"])
        self.assertIn("BUILDCRATE_C_COMPILER is unavailable", run["stages"][0]["error"])
        self.assertIn("BUILDCRATE_C_COMPILER is unavailable", self.client.get(f"{url}/stages/0/log").json()["log"])
        (self.source / "CMakeLists.txt").touch()
        (self.crate / "kits.json").write_text(json.dumps({"kits": [{"name": "no-compiler"}]}))
        response = self.client.post(f"{self.base}/pipeline-runs", json={
            "pipeline": "variables", "kit": "no-compiler", "variant": "Debug",
        })
        self.assertEqual(response.status_code, 202, response.text)
        url = f"{self.base}/pipeline-runs/{response.json()['id']}"
        run = self.wait_for(lambda: (
            data if (data := self.client.get(url).json())["finished_at"] else None
        ))
        self.assertEqual(run["status"], "failed")
        self.assertIn("BUILDCRATE_C_COMPILER is unavailable", run["stages"][0]["error"])

    def test_reject_invalid_edits_without_overwriting(self) -> None:
        url = f"{self.base}/pipelines/ci"
        valid = {"stages": [{"name": "Build", "command": ["make"]}]}
        self.assertEqual(self.client.post(url, json=valid).status_code, 201)
        invalid = [
            {"stages": []},
            {"stages": [{"name": " ", "command": ["make"]}]},
            {"stages": [{"name": "Build", "command": []}]},
            {"stages": [{"name": "Build", "command": ["  "]}]},
            {"stages": [{"name": "Build", "command": ["make", "\0"]}]},
            {"stages": [{"name": "Build", "command": ["make"], "extra": True}]},
            {"stages": [{"name": "Build", "command": ["make"], "progress": "unknown"}]},
            {"stages": [{"name": "Build", "command": ["make"], "junit_report": "report.xml"}]},
            {"stages": [{"name": "Build", "command": ["make"], "progress": "ctest", "junit_report": " "}]},
        ]
        for definition in invalid:
            with self.subTest(definition=definition):
                self.assertEqual(self.client.put(url, json=definition).status_code, 422)
                self.assertEqual(self.client.get(url).json(), valid)
        with self.assertRaises(ValueError):
            save_pipeline("example", "../outside", PipelineDefinition.model_validate(valid), create=True)
        self.assertEqual(self.client.get(f"{self.base}/pipelines/missing").status_code, 404)
        self.assertEqual(self.client.get("/api/projects/missing/pipelines/ci").status_code, 404)
        page = self.client.get("/dashboard/projects/example").text
        self.assertIn('aria-controls="pipeline-reference"', page)
        self.assertIn('class="pipeline-editor"', page)
