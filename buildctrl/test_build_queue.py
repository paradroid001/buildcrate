import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from .build_queue import BuildQueue, QueueEntry


class BuildQueueTests(TestCase):
    def test_concurrent_submissions_run_once_in_queue_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = BuildQueue(Path(directory))
            started = threading.Event()
            release = threading.Event()
            order = []

            def submit(job_id):
                def run():
                    if job_id == "first":
                        started.set()
                        release.wait(5)
                    order.append(job_id)
                    return "succeeded"

                queue.submit(QueueEntry(
                    id=job_id, project="example", kind="build", description=job_id,
                    status="queued", submitted_at=datetime.now(timezone.utc),
                ), run, lambda exc: self.fail(str(exc)))

            submit("first")
            self.assertTrue(started.wait(5))
            try:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(submit, [str(index) for index in range(12)]))
                expected = [entry.id for entry in queue.entries()]
            finally:
                release.set()
            for _ in range(500):
                history = queue.entries()
                if all(entry.status == "succeeded" for entry in history):
                    break
                time.sleep(0.01)
            self.assertEqual(order, expected)
            self.assertEqual(len(history), 13)
            self.assertTrue(all(entry.status == "succeeded" for entry in history))
            queue._lock_file.close()

    def test_failure_does_not_stop_later_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = BuildQueue(Path(directory))
            finished = threading.Event()
            failures = []

            def fail_run():
                raise ValueError("unexpected failure")

            def succeed():
                finished.set()
                return "succeeded"

            def entry(job_id):
                return QueueEntry(
                    id=job_id, project="example", kind="build", description=job_id,
                    status="queued", submitted_at=datetime.now(timezone.utc),
                )

            with self.assertLogs("buildctrl.build_queue", level="ERROR"):
                queue.submit(entry("first"), fail_run, failures.append)
                queue.submit(entry("second"), succeed, failures.append)
                self.assertTrue(finished.wait(5))
            self.assertEqual(str(failures[0]), "unexpected failure")
            for _ in range(100):
                history = queue.entries()
                if all(item.status not in ("queued", "running") for item in history):
                    break
                time.sleep(0.01)
            self.assertEqual([item.status for item in history], ["succeeded", "failed"])
            self.assertEqual(history[1].error, "unexpected failure")
            queue._lock_file.close()

    def test_restart_marks_unfinished_entries_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = BuildQueue(root)
            with sqlite3.connect(root / "build-queue.sqlite3") as db:
                for job_id, status in (("one", "running"), ("two", "queued")):
                    db.execute(
                        "INSERT INTO queue "
                        "(id, project, kind, description, status, submitted_at, "
                        "started_at, finished_at, error) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (job_id, "project", "build", "debug", status,
                         datetime.now(timezone.utc).isoformat(), None, None, None),
                    )
            queue._lock_file.close()
            recovered = BuildQueue(root)
            entries = recovered.entries()
            self.assertEqual([entry.status for entry in entries], ["interrupted", "interrupted"])
            self.assertTrue(all(entry.finished_at and entry.error for entry in entries))
            recovered._lock_file.close()

    def test_queue_stops_if_final_state_cannot_be_saved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = BuildQueue(Path(directory))
            started = threading.Event()
            release = threading.Event()
            failed = threading.Event()
            ran_waiting = threading.Event()
            original_update = queue._update

            def update(job_id, status, error=None):
                if status == "succeeded":
                    raise sqlite3.OperationalError("disk full")
                original_update(job_id, status, error)

            def run_first():
                started.set()
                release.wait(5)
                return "succeeded"

            def run_waiting():
                ran_waiting.set()
                return "succeeded"

            def entry(job_id):
                return QueueEntry(
                    id=job_id, project="example", kind="build", description=job_id,
                    status="queued", submitted_at=datetime.now(timezone.utc),
                )

            with patch.object(queue, "_update", side_effect=update), self.assertLogs("buildctrl.build_queue"):
                queue.submit(entry("first"), run_first, lambda exc: None)
                self.assertTrue(started.wait(5))
                queue.submit(entry("second"), run_waiting, lambda exc: failed.set())
                release.set()
                self.assertTrue(failed.wait(5))
            self.assertFalse(ran_waiting.is_set())
            with self.assertRaisesRegex(OSError, "disk full"):
                queue.entries()
            with self.assertRaisesRegex(OSError, "disk full"):
                queue.submit(entry("third"), run_waiting, lambda exc: None)
            queue._lock_file.close()

    def test_child_keeps_queue_locked_after_controller_exits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = BuildQueue(root)
            release = root / "release"
            child = subprocess.Popen(
                [sys.executable, "-c",
                 "import pathlib,sys,time\n"
                 "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.01)",
                 str(release)],
                pass_fds=(queue.lock_fd,),
            )
            try:
                queue._lock_file.close()
                with self.assertRaisesRegex(OSError, "owns the build queue"):
                    BuildQueue(root)
            finally:
                release.touch()
                child.wait(timeout=5)
            recovered = BuildQueue(root)
            recovered._lock_file.close()

