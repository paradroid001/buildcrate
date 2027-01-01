from __future__ import annotations

import codecs
import json
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .build_queue import QueueEntry, get_build_queue
from .projects import (
    BuildHistoryEntry, BuildRequest, KitDefinition, TestSummary, _available_kits, _available_variants, _build_system,
    _changed_output_counts, _commands_for, _ctest_command, _follow_up_command, _git_snapshot, _output_snapshot, _project_crate,
    _read_test_summary, _resolve_project, _write_json, get_crates_root, _initialize_project_layout,
)

logger = logging.getLogger(__name__)

_VARIABLES = {
    "BUILDCRATE_SOURCE_DIR", "BUILDCRATE_CRATE_DIR", "BUILDCRATE_OUTPUT_DIR",
    "BUILDCRATE_PROJECT", "BUILDCRATE_PIPELINE", "BUILDCRATE_RUN_ID",
    "BUILDCRATE_RUN_DIR", "BUILDCRATE_LOG_DIR", "BUILDCRATE_STAGE_INDEX",
    "BUILDCRATE_STAGE_NAME", "BUILDCRATE_STAGE_LOG", "BUILDCRATE_KIT",
    "BUILDCRATE_VARIANT", "BUILDCRATE_BUILD_DIR", "BUILDCRATE_C_COMPILER",
    "BUILDCRATE_CXX_COMPILER",
}
_PLACEHOLDER = re.compile(r"\$\{(BUILDCRATE_[A-Z0-9_]+)\}")
_CTEST_PROGRESS = re.compile(rb"^\s*(\d+)\s*/\s*(\d+)\s+Test\s+#\d+:")


class PipelineStageDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    command: list[str] = Field(min_length=1)
    progress: Literal["ctest"] | None = None
    junit_report: str | None = Field(default=None, min_length=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Stage names must not be empty")
        return value

    @field_validator("command")
    @classmethod
    def validate_command(cls, value: list[str]) -> list[str]:
        if not value[0].strip():
            raise ValueError("Command executables must not be empty")
        if any("\0" in argument for argument in value):
            raise ValueError("Command arguments must not contain null bytes")
        return value

    @model_validator(mode="after")
    def validate_report(self) -> PipelineStageDefinition:
        if self.junit_report is not None:
            if self.progress != "ctest":
                raise ValueError("A JUnit report requires the CTest progress interpreter")
            if not self.junit_report.strip() or "\0" in self.junit_report:
                raise ValueError("JUnit report paths must not be empty or contain null bytes")
        return self


class PipelineDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stages: list[PipelineStageDefinition] = Field(min_length=1)


class PipelineStageSuggestion(PipelineStageDefinition):
    kind: Literal["configure", "build", "test"]


class StageProgress(BaseModel):
    completed: int
    total: int


class PipelineStage(BaseModel):
    name: str
    status: Literal["pending", "running", "succeeded", "failed", "skipped", "interrupted"]
    return_code: int | None = None
    error: str | None = None
    progress: StageProgress | None = None
    tests: TestSummary | None = None
    report_error: str | None = None


class PipelineRun(BaseModel):
    id: str
    project: str
    pipeline: str
    kit: str | None = None
    variant: str | None = None
    status: Literal["queued", "running", "succeeded", "failed", "interrupted"]
    stages: list[PipelineStage]
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    git_branch: str | None = None
    git_commit: str | None = None
    files_built: int | None = None
    objects_built: int | None = None


class PipelineRequest(BaseModel):
    pipeline: str = Field(min_length=1)
    kit: str | None = None
    variant: str | None = None


class StageLog(BaseModel):
    log: str
    next_offset: int


@dataclass
class _ProgressReader:
    offset: int = 0
    pending: bytes = b""
    discard_line: bool = False


@dataclass
class _RunRecord:
    run: PipelineRun
    directory: Path
    queue_lock_fd: int
    lock: threading.Lock = field(default_factory=threading.Lock)
    queue_finished: threading.Event = field(default_factory=threading.Event)
    progress_readers: dict[int, _ProgressReader] = field(default_factory=dict)
    output_directory: Path | None = None
    initial_outputs: dict[str, tuple[int, int]] = field(default_factory=dict)


_runs: dict[str, _RunRecord] = {}
_runs_lock = threading.Lock()


def _project(name: str) -> Path:
    project = _resolve_project(name)
    if project is None:
        raise FileNotFoundError("Project not found or source is unavailable")
    _initialize_project_layout(project)
    return project


def _pipeline_path(project: Path, name: str) -> Path:
    if not name.strip() or "\0" in name or name.startswith(".") or Path(name).name != name or "/" in name:
        raise ValueError("Invalid pipeline name")
    return _project_crate(project) / "pipelines" / f"{name}.json"


def list_pipelines(name: str) -> list[str]:
    directory = _project_crate(_project(name)) / "pipelines"
    if not directory.exists():
        return []
    return sorted(
        (path.stem for path in directory.glob("*.json") if path.is_file() and not path.name.startswith(".")),
        key=str.casefold,
    )


def get_pipeline(name: str, pipeline: str) -> PipelineDefinition:
    path = _pipeline_path(_project(name), pipeline)
    if not path.is_file():
        raise FileNotFoundError("Pipeline not found")
    try:
        return PipelineDefinition.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid pipeline {pipeline}: {exc}") from exc


def _replace_build_paths(
    command: list[str], project: Path, output: Path, output_root: Path,
) -> list[str]:
    return [
        argument
        .replace(str(output), "${BUILDCRATE_BUILD_DIR}")
        .replace(str(output_root), "${BUILDCRATE_OUTPUT_DIR}")
        .replace(str(project), "${BUILDCRATE_SOURCE_DIR}")
        for argument in command
    ]


def get_pipeline_suggestions(
    name: str, kit: str, variant: str, target: str = "all",
) -> list[PipelineStageSuggestion]:
    project = _project(name)
    selection = BuildRequest(kit=kit, variant=variant, target=target)
    build_system = _build_system(project)
    selected_kit = next(
        (candidate for candidate in _available_kits(project, build_system) if candidate.name == kit),
        None,
    )
    if selected_kit is None:
        raise ValueError("Invalid or unavailable kit")
    if variant not in _available_variants(build_system):
        raise ValueError("Invalid variant")

    crate_output = _project_crate(project) / "build"
    build_directory = crate_output / selection.kit / selection.variant
    configure_commands = _commands_for(
        build_system or "", project, build_directory, selected_kit,
        selection.variant, selection.target,
    )
    suggestions: list[PipelineStageSuggestion] = []

    if build_system in {"cmake", "meson"} and configure_commands:
        suggestions.append(PipelineStageSuggestion(
            kind="configure",
            name="Configure",
            command=_replace_build_paths(
                configure_commands[0], project, build_directory, crate_output,
            ),
        ))

    build_command = (
        configure_commands[0]
        if build_system == "make" and configure_commands
        else _follow_up_command(build_system or "", build_directory, selection.target)
    )
    if build_command is not None:
        suggestions.append(PipelineStageSuggestion(
            kind="build",
            name="Build all targets" if selection.target == "all" else f"Build {selection.target}",
            command=_replace_build_paths(
                build_command, project, build_directory, crate_output,
            ),
        ))

    if build_system == "cmake":
        report = "${BUILDCRATE_RUN_DIR}/tests.xml"
        suggestions.append(PipelineStageSuggestion(
            kind="test",
            name="Run tests",
            command=_ctest_command(Path("${BUILDCRATE_BUILD_DIR}"), report),
            progress="ctest",
            junit_report=report,
        ))
    return suggestions


def save_pipeline(name: str, pipeline: str, definition: PipelineDefinition, *, create: bool) -> None:
    path = _pipeline_path(_project(name), pipeline)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not create and not path.is_file():
        raise FileNotFoundError("Pipeline not found")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(definition.model_dump(exclude_unset=True), file, indent=2)
            file.write("\n")
        if create:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _save(record: _RunRecord) -> None:
    _write_json(record.directory / "run.json", record.run.model_dump(mode="json"))


def _update_progress(record: _RunRecord, index: int) -> bool:
    reader = record.progress_readers.get(index)
    if reader is None:
        return False
    path = record.directory / f"{index}.log"
    if not path.exists():
        return False
    changed = False
    with path.open("rb") as log:
        log.seek(reader.offset)
        while chunk := log.read(65536):
            reader.offset += len(chunk)
            parts = chunk.split(b"\n")
            for part in parts[:-1]:
                if not reader.discard_line:
                    line = reader.pending + part
                    match = _CTEST_PROGRESS.match(line)
                    if match:
                        completed, total = map(int, match.groups())
                        previous = record.run.stages[index].progress
                        if 0 < completed <= total and (
                            previous is None or total != previous.total or completed >= previous.completed
                        ):
                            progress = StageProgress(completed=completed, total=total)
                            if progress != previous:
                                record.run.stages[index].progress = progress
                                changed = True
                reader.pending = b""
                reader.discard_line = False
            if not reader.discard_line:
                reader.pending += parts[-1]
                if len(reader.pending) > 65536:
                    reader.pending = b""
                    reader.discard_line = True
    return changed


def _execute(
    record: _RunRecord, definition: PipelineDefinition, project: Path,
    kit: KitDefinition | None, variant: str | None,
) -> None:
    crate = _project_crate(project)
    env = os.environ.copy()
    for variable in _VARIABLES:
        env.pop(variable, None)
    env.update({
        "BUILDCRATE_SOURCE_DIR": str(project),
        "BUILDCRATE_CRATE_DIR": str(crate),
        "BUILDCRATE_OUTPUT_DIR": str(crate / "build"),
        "BUILDCRATE_PROJECT": record.run.project,
        "BUILDCRATE_PIPELINE": record.run.pipeline,
        "BUILDCRATE_RUN_ID": record.run.id,
        "BUILDCRATE_RUN_DIR": str(record.directory),
        "BUILDCRATE_LOG_DIR": str(crate / "logs"),
    })
    if kit is not None and variant is not None:
        env.update({
            "BUILDCRATE_KIT": kit.name,
            "BUILDCRATE_VARIANT": variant,
            "BUILDCRATE_BUILD_DIR": str(crate / "build" / kit.name / variant),
        })
        if kit.c_compiler:
            env["BUILDCRATE_C_COMPILER"] = kit.c_compiler
        if kit.cxx_compiler:
            env["BUILDCRATE_CXX_COMPILER"] = kit.cxx_compiler
    with record.lock:
        record.run.started_at = datetime.now(timezone.utc)
        record.run.status = "running"
        _save(record)
    for index, stage in enumerate(definition.stages):
        stage_env = env | {
            "BUILDCRATE_STAGE_INDEX": str(index),
            "BUILDCRATE_STAGE_NAME": stage.name,
            "BUILDCRATE_STAGE_LOG": str(record.directory / f"{index}.log"),
        }
        with record.lock:
            record.run.stages[index].status = "running"
            _save(record)
        try:
            with (record.directory / f"{index}.log").open("wb") as log:
                try:
                    def expand(match: re.Match[str]) -> str:
                        name = match.group(1)
                        if name not in _VARIABLES:
                            return match.group(0)
                        if name not in stage_env:
                            raise ValueError(f"Pipeline variable {name} is unavailable for this run")
                        return stage_env[name]

                    command = [_PLACEHOLDER.sub(expand, argument) for argument in stage.command]
                    report_path = (
                        project / _PLACEHOLDER.sub(expand, stage.junit_report)
                        if stage.junit_report is not None else None
                    )
                    log.write(f"$ {shlex.join(command)}\n".encode("utf-8"))
                    log.flush()
                    if stage.progress == "ctest":
                        with record.lock:
                            record.progress_readers[index] = _ProgressReader(offset=log.tell())
                    process = subprocess.Popen(
                        command, cwd=project, env=stage_env,
                        stdout=log, stderr=subprocess.STDOUT,
                        pass_fds=(record.queue_lock_fd,),
                    )
                    return_code = process.wait()
                    if report_path is not None:
                        try:
                            tests = _read_test_summary(report_path)
                            report_error = None if tests is not None else f"Could not read JUnit report: {report_path}"
                        except (OSError, ValueError) as exc:
                            tests = None
                            report_error = f"Could not read JUnit report {report_path}: {exc}"
                        with record.lock:
                            record.run.stages[index].tests = tests
                            record.run.stages[index].report_error = report_error
                except (OSError, ValueError) as exc:
                    log.write(f"Could not start command: {exc}\n".encode("utf-8"))
                    with record.lock:
                        record.run.stages[index].error = str(exc)
                    return_code = 1
        except OSError as exc:
            with record.lock:
                record.run.stages[index].error = f"Could not write stage log: {exc}"
            return_code = 1
        with record.lock:
            _update_progress(record, index)
            result = record.run.stages[index]
            result.return_code = return_code
            result.status = "succeeded" if return_code == 0 else "failed"
            if return_code:
                for remaining in record.run.stages[index + 1:]:
                    remaining.status = "skipped"
                record.run.status = "failed"
            _save(record)
        if return_code:
            break
    with record.lock:
        if record.run.status != "failed":
            record.run.status = "succeeded"
        record.run.finished_at = datetime.now(timezone.utc)
        if record.output_directory is not None:
            record.run.files_built, record.run.objects_built = _changed_output_counts(
                record.output_directory, record.initial_outputs
            )
        _save(record)


def _run_pipeline(
    record: _RunRecord, definition: PipelineDefinition, project: Path,
    kit: KitDefinition | None, variant: str | None,
) -> None:
    try:
        _execute(record, definition, project, kit, variant)
    except OSError as exc:
        logger.exception("Pipeline %s failed", record.run.id)
        _fail_pipeline(record, exc)


def _fail_pipeline(record: _RunRecord, exc: Exception) -> None:
    with record.lock:
        for stage in record.run.stages:
            if stage.status == "running":
                stage.status = "failed"
                stage.error = str(exc)
            elif stage.status == "pending":
                stage.status = "skipped"
        record.run.status = "failed"
        record.run.finished_at = datetime.now(timezone.utc)
        record.run.error = str(exc)
        if record.output_directory is not None:
            record.run.files_built, record.run.objects_built = _changed_output_counts(
                record.output_directory, record.initial_outputs
            )
        _save(record)


def start_pipeline(
    name: str, pipeline: str, kit: str | None = None, variant: str | None = None,
) -> PipelineRun:
    project = _project(name)
    definition = get_pipeline(name, pipeline)
    if (kit is None) != (variant is None):
        raise ValueError("Kit and variant must be specified together")
    selected_kit = None
    if kit is not None and variant is not None:
        build_system = _build_system(project)
        selected_kit = next(
            (candidate for candidate in _available_kits(project, build_system) if candidate.name == kit),
            None,
        )
        if selected_kit is None or kit in (".", "..") or Path(kit).name != kit:
            raise ValueError("Invalid or unavailable kit")
        if variant not in _available_variants(build_system):
            raise ValueError("Invalid variant")
    git_branch, git_commit, _ = _git_snapshot(project)
    run = PipelineRun(
        id=str(uuid.uuid4()), project=name, pipeline=pipeline, status="queued",
        kit=kit, variant=variant,
        stages=[PipelineStage(name=stage.name, status="pending") for stage in definition.stages],
        created_at=datetime.now(timezone.utc),
        git_branch=git_branch, git_commit=git_commit,
    )
    directory = _project_crate(project) / "logs" / "pipelines" / run.id
    queue = get_build_queue(get_crates_root())
    directory.mkdir(parents=True)
    output_directory = _project_crate(project) / "build"
    if kit and variant:
        output_directory /= kit
        output_directory /= variant
    record = _RunRecord(
        run=run, directory=directory, queue_lock_fd=queue.lock_fd,
        output_directory=output_directory,
        initial_outputs=_output_snapshot(output_directory) if output_directory else {},
    )
    _save(record)
    with _runs_lock:
        _runs[run.id] = record
    def run_pipeline() -> Literal["succeeded", "failed"]:
        _run_pipeline(record, definition, project, selected_kit, variant)
        with record.lock:
            return "succeeded" if run.status == "succeeded" else "failed"

    try:
        queue.submit(
            QueueEntry(
                id=run.id, project=name, kind="pipeline", description=pipeline,
                status="queued", submitted_at=run.created_at,
                git_branch=git_branch, git_commit=git_commit,
            ),
            run_pipeline, lambda exc: _fail_pipeline(record, exc), record.queue_finished.set,
        )
    except (OSError, sqlite3.Error) as exc:
        _fail_pipeline(record, exc)
        record.queue_finished.set()
        raise
    with record.lock:
        result = run.model_copy(deep=True)
        if not record.queue_finished.is_set():
            result.finished_at = None
            if result.status in ("succeeded", "failed"):
                result.status = "running"
        return result


def get_pipeline_run(name: str, run_id: str) -> PipelineRun:
    project = _project(name)
    try:
        if str(uuid.UUID(run_id)) != run_id:
            raise ValueError
    except ValueError as exc:
        raise FileNotFoundError("Pipeline run not found") from exc
    with _runs_lock:
        record = _runs.get(run_id)
    if record is not None and record.run.project == name and record.directory == _project_crate(project) / "logs" / "pipelines" / run_id:
        with record.lock:
            changed = False
            for index in record.progress_readers:
                if record.run.stages[index].status == "running":
                    changed = _update_progress(record, index) or changed
            if changed:
                _save(record)
            result = record.run.model_copy(deep=True)
            if not record.queue_finished.is_set():
                result.finished_at = None
                if result.status in ("succeeded", "failed"):
                    result.status = "running"
            return result
    path = _project_crate(project) / "logs" / "pipelines" / run_id / "run.json"
    if not path.is_file():
        raise FileNotFoundError("Pipeline run not found")
    run = PipelineRun.model_validate_json(path.read_text(encoding="utf-8"))
    if run.status in ("queued", "running"):
        run.status = "interrupted"
        for stage in run.stages:
            if stage.status == "running":
                stage.status = "interrupted"
            elif stage.status == "pending":
                stage.status = "skipped"
    return run


def list_pipeline_runs(name: str) -> list[PipelineRun]:
    directory = _project_crate(_project(name)) / "logs" / "pipelines"
    if not directory.exists():
        return []
    runs = [get_pipeline_run(name, path.name) for path in directory.iterdir() if (path / "run.json").is_file()]
    return sorted(runs, key=lambda run: run.created_at, reverse=True)


def pipeline_build_history(name: str) -> list[BuildHistoryEntry]:
    entries = []
    for run in list_pipeline_runs(name):
        if run.status not in ("succeeded", "failed") or run.finished_at is None:
            continue
        summaries = [stage.tests for stage in run.stages if stage.tests is not None]
        tests = TestSummary(
            total=sum(summary.total for summary in summaries),
            passed=sum(summary.passed for summary in summaries),
            failed=sum(summary.failed for summary in summaries),
            skipped=sum(summary.skipped for summary in summaries),
            duration=sum(summary.duration for summary in summaries),
        ) if summaries else None
        failed_stage = next((stage for stage in run.stages if stage.status == "failed"), None)
        entries.append(BuildHistoryEntry(
            id=run.id, kind="pipeline", pipeline=run.pipeline,
            kit=run.kit or "Unspecified", variant=run.variant or "—",
            target=f"Pipeline: {run.pipeline}", run_tests=tests is not None,
            status=run.status,
            return_code=failed_stage.return_code if failed_stage else (0 if run.status == "succeeded" else None),
            started_at=run.started_at or run.created_at, finished_at=run.finished_at,
            duration_seconds=max((run.finished_at - (run.started_at or run.created_at)).total_seconds(), 0.0),
            tests=tests,
            git_branch=run.git_branch,
            git_commit=run.git_commit,
            files_built=run.files_built,
            objects_built=run.objects_built,
        ))
    return entries


def get_stage_log(name: str, run_id: str, index: int, offset: int) -> StageLog:
    run = get_pipeline_run(name, run_id)
    if index < 0 or index >= len(run.stages):
        raise FileNotFoundError("Stage not found")
    path = _project_crate(_project(name)) / "logs" / "pipelines" / run_id / f"{index}.log"
    if not path.exists():
        return StageLog(log="", next_offset=0)
    with path.open("rb") as log:
        log.seek(offset)
        data = log.read(65536)
        at_end = log.tell() >= os.fstat(log.fileno()).st_size
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    text = decoder.decode(data, final=at_end and run.stages[index].status not in ("pending", "running"))
    pending = len(decoder.getstate()[0])
    return StageLog(log=text, next_offset=offset + len(data) - pending)
