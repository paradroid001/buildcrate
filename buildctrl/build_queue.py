from __future__ import annotations

import fcntl
import logging
import sqlite3
import threading
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel


logger = logging.getLogger(__name__)
QueueStatus = Literal["queued", "running", "succeeded", "failed", "interrupted"]


class QueueEntry(BaseModel):
    id: str
    project: str
    kind: Literal["build", "pipeline"]
    description: str
    status: QueueStatus
    submitted_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    git_branch: str | None = None
    git_commit: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _Task:
    entry: QueueEntry
    run: Callable[[], Literal["succeeded", "failed"]]
    fail: Callable[[Exception], None]
    complete: Callable[[], None]


class BuildQueue:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self._lock_file = (root / ".build-queue.lock").open("a")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock_file.close()
            raise OSError("Another Buildcrate process owns the build queue")
        self._database = root / "build-queue.sqlite3"
        self._lock = threading.Lock()
        self._pending: deque[_Task] = deque()
        self._worker: threading.Thread | None = None
        self._error: str | None = None
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    """CREATE TABLE IF NOT EXISTS queue (
                        id TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL,
                        description TEXT NOT NULL, status TEXT NOT NULL,
                        submitted_at TEXT NOT NULL, started_at TEXT,
                        finished_at TEXT, error TEXT
                    )"""
                )
                columns = {
                    row["name"]
                    for row in db.execute("PRAGMA table_info(queue)").fetchall()
                }
                for name in ("git_branch", "git_commit"):
                    if name not in columns:
                        db.execute(f"ALTER TABLE queue ADD COLUMN {name} TEXT")
                db.execute(
                    "UPDATE queue SET status = 'interrupted', finished_at = ?, "
                    "error = 'Build controller stopped before completion' "
                    "WHERE status IN ('queued', 'running')",
                    (_now(),),
                )
        except Exception:
            self._lock_file.close()
            raise

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._database)
        db.row_factory = sqlite3.Row
        return db

    @property
    def lock_fd(self) -> int:
        return self._lock_file.fileno()

    def submit(
        self, entry: QueueEntry, run: Callable[[], Literal["succeeded", "failed"]],
        fail: Callable[[Exception], None],
        complete: Callable[[], None] = lambda: None,
    ) -> None:
        task = _Task(entry, run, fail, complete)
        with self._lock:
            if self._error:
                raise OSError(self._error)
            with closing(self._connect()) as db, db:
                db.execute(
                    "INSERT INTO queue "
                    "(id, project, kind, description, status, submitted_at, "
                    "started_at, finished_at, error, git_branch, git_commit) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry.id, entry.project, entry.kind, entry.description, entry.status,
                     entry.submitted_at.isoformat(), None, None, None,
                     entry.git_branch, entry.git_commit),
                )
            self._pending.append(task)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="build-queue", daemon=True)
                try:
                    self._worker.start()
                except RuntimeError as exc:
                    self._worker = None
                    self._pending.pop()
                    self._update(entry.id, "failed", error=str(exc))
                    raise OSError(f"Could not start build queue worker: {exc}") from exc

    def _update(self, job_id: str, status: QueueStatus, error: str | None = None) -> None:
        with closing(self._connect()) as db, db:
            if status == "running":
                db.execute("UPDATE queue SET status = ?, started_at = ? WHERE id = ?",
                           (status, _now(), job_id))
            else:
                db.execute("UPDATE queue SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                           (status, _now(), error, job_id))

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._worker = None
                    return
                task = self._pending.popleft()
            error = None
            try:
                self._update(task.entry.id, "running")
                status = task.run()
            except Exception as exc:
                logger.exception("Queue job %s failed", task.entry.id)
                status = "failed"
                error = str(exc)
                try:
                    task.fail(exc)
                except Exception:
                    logger.exception("Could not record failure for queue job %s", task.entry.id)
            try:
                self._update(task.entry.id, status, error)
            except sqlite3.Error as exc:
                logger.exception("Could not update queue job %s", task.entry.id)
                with self._lock:
                    self._error = f"Could not save queue state: {exc}"
                    pending = list(self._pending)
                    self._pending.clear()
                    self._worker = None
                for waiting in pending:
                    try:
                        waiting.fail(OSError(self._error))
                    except Exception:
                        logger.exception("Could not record failure for queue job %s", waiting.entry.id)
                    finally:
                        waiting.complete()
                return
            finally:
                task.complete()

    def entries(self, history_limit: int = 50) -> list[QueueEntry]:
        with self._lock:
            if self._error:
                raise OSError(self._error)
        with closing(self._connect()) as db:
            active = db.execute(
                "SELECT * FROM queue WHERE status IN ('queued', 'running') ORDER BY rowid"
            ).fetchall()
            history = db.execute(
                "SELECT * FROM queue WHERE status NOT IN ('queued', 'running') "
                "ORDER BY rowid DESC LIMIT ?", (history_limit,)
            ).fetchall()
        return [QueueEntry.model_validate(dict(row)) for row in active + history]


_queues: dict[Path, BuildQueue] = {}
_queues_lock = threading.Lock()


def get_build_queue(root: Path) -> BuildQueue:
    root = root.resolve()
    with _queues_lock:
        if root not in _queues:
            _queues[root] = BuildQueue(root)
        return _queues[root]
