from __future__ import annotations

import os
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .build_queue import QueueEntry, get_build_queue


logger = logging.getLogger(__name__)
DEFAULT_PROJECTS_ROOT = Path("/projects")
BUILD_TIMEOUT_SECONDS = 120


class ProjectStatus(BaseModel):
    name: str
    configuration_directory: str
    source_directory: str
    source_target: str | None
    source_available: bool
    output_directory: str
    build_system: str | None
    buildable: bool
    kits: list[str]
    variants: list[str]
    git_branch: str | None = None
    git_commit: str | None = None
    git_dirty: bool = False
    configuration_error: str | None = None


class ProjectSnapshot(BaseModel):
    generated_at: datetime
    projects_root: str
    projects: list[ProjectStatus]


class CreateProjectRequest(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")
    source_directory: str = Field(min_length=1)


class UpdateProjectSourceRequest(BaseModel):
    source_directory: str = Field(min_length=1)


class MountRequest(BaseModel):
    host: str = Field(min_length=1)
    name: str | None = None


class MountStatus(BaseModel):
    host: str
    name: str
    target: str


class DirectoryEntry(BaseModel):
    name: str
    path: str


class DirectoryListing(BaseModel):
    path: str
    parent: str | None
    entries: list[DirectoryEntry]


class BuildRequest(BaseModel):
    kit: str = Field(default="linux", pattern=r"^[A-Za-z0-9_.-]+$")
    variant: Literal["Debug", "Release", "RelWithDebInfo", "MinSizeRel"] = "Debug"
    target: str = Field(default="all", pattern=r"^[A-Za-z0-9_.:+/-]+$")
    run_tests: bool = False


class TestSummary(BaseModel):
    total: int
    passed: int
    failed: int
    skipped: int
    duration: float


class BuildHistoryEntry(BaseModel):
    id: str
    kind: Literal["build", "pipeline"] = "build"
    pipeline: str | None = None
    kit: str
    variant: str
    target: str
    run_tests: bool
    status: Literal["succeeded", "failed"]
    return_code: int | None
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    tests: TestSummary | None = None
    git_branch: str | None = None
    git_commit: str | None = None
    files_built: int | None = None
    objects_built: int | None = None


class BuildHistory(BaseModel):
    project: str
    builds: list[BuildHistoryEntry]


class BuildJob(BaseModel):
    id: str
    project: str
    kit: str
    variant: str
    target: str
    run_tests: bool = False
    status: Literal["queued", "running", "succeeded", "failed", "interrupted"]
    output_directory: str
    commands: list[list[str]]
    return_code: int | None
    created_at: datetime
    finished_at: datetime | None


class BuildLog(BaseModel):
    id: str
    status: Literal["queued", "running", "succeeded", "failed", "interrupted"]
    log: str
    offset: int
    next_offset: int
    finished: bool
    return_code: int | None
    tests: TestSummary | None = None


class OutputEntry(BaseModel):
    name: str
    path: str
    directory: bool
    size: int | None


class OutputListing(BaseModel):
    project: str
    path: str
    entries: list[OutputEntry]


class ProjectBuildOptions(BaseModel):
    kits: list[str]
    variants: list[str]
    targets: list[str]
    selected_kit: str
    selected_variant: str
    error: str | None = None


class KitDefinition(BaseModel):
    name: str
    cmake_system_name: str | None = None
    c_compiler: str | None = None
    cxx_compiler: str | None = None
    command_prefix: list[str] = Field(default_factory=list)


@dataclass
class _BuildRecord:
    job: BuildJob
    project_directory: Path
    output_directory: Path
    build_system: str
    log_path: Path
    queue_lock_fd: int
    started_at: datetime | None = None
    git_branch: str | None = None
    git_commit: str | None = None
    initial_outputs: dict[str, tuple[int, int]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    queue_finished: threading.Event = field(default_factory=threading.Event)


_build_records: dict[str, _BuildRecord] = {}
_build_records_lock = threading.Lock()
_project_management_lock = threading.Lock()
_project_layout_lock = threading.RLock()
_history_lock = threading.Lock()
_compile_commands_lock = threading.Lock()


def get_projects_root() -> Path:
    return Path(
        os.environ.get("BUILDCRATE_PROJECTS_ROOT", DEFAULT_PROJECTS_ROOT)
    ).resolve()


def get_crates_root() -> Path:
    if "CRATES_ROOT" in os.environ:
        root = Path(os.environ["CRATES_ROOT"]).resolve()
    elif "BUILDCRATE_PROJECTS_ROOT" in os.environ:
        root = (get_projects_root() / ".crates").resolve()
    else:
        root = Path("/crates").resolve()
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / "buildcrate_config.json"
    if not config_path.exists():
        temporary = config_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps({"mounts": []}, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(config_path)
    return root


def get_source_root() -> Path:
    return Path(
        os.environ.get("BUILDCRATE_SOURCE_ROOT", "/source")
    ).resolve()


def _read_buildcrate_config() -> dict:
    config_path = get_crates_root() / "buildcrate_config.json"
    if not config_path.exists():
        return {"mounts": []}
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"{config_path}: expected an object")
    if not isinstance(config.get("mounts", []), list):
        raise ValueError(f"{config_path}: mounts must be an array")
    if "projects" in config and not isinstance(config["projects"], list):
        raise ValueError(f"{config_path}: projects must be an array")
    return config


def _write_buildcrate_config(config: dict) -> None:
    crates_root = get_crates_root()
    config_path = crates_root / "buildcrate_config.json"
    temporary = config_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    temporary.replace(config_path)


def _sanitize_mount_name(name: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip(".-")
    return sanitized or "mount"


def get_mounts() -> list[MountStatus]:
    config = _read_buildcrate_config()
    result = []
    names = set()
    for index, mount in enumerate(config.get("mounts", [])):
        if isinstance(mount, str):
            host = mount
            name = None
        elif isinstance(mount, dict):
            host = mount.get("host") or mount.get("path")
            name = mount.get("name")
        else:
            raise ValueError(f"mounts[{index}] must be a string or object")
        if not isinstance(host, str) or not host:
            raise ValueError(f"mounts[{index}] has no host directory")
        name = _sanitize_mount_name(
            name if isinstance(name, str) and name else Path(host).name or f"mount-{index + 1}"
        )
        if name in names:
            raise ValueError(f"duplicate source mount name {name!r}")
        names.add(name)
        result.append(MountStatus(host=host, name=name, target=f"/source/{name}"))
    return result


def add_mount(host: str, name: str | None = None) -> MountStatus:
    # Host paths are resolved and validated by the host-side launcher.
    mount_name = _sanitize_mount_name(
        name or Path(host).name or f"mount-{len(get_mounts()) + 1}"
    )
    if any(mount.name == mount_name for mount in get_mounts()):
        raise FileExistsError(f"Mount '{mount_name}' already exists")

    config = _read_buildcrate_config()
    mounts = config.setdefault("mounts", [])
    mounts.append({"host": host, "name": mount_name})
    _write_buildcrate_config(config)
    return MountStatus(host=host, name=mount_name, target=f"/source/{mount_name}")


def remove_mount(name: str) -> None:
    config = _read_buildcrate_config()
    mounts = config.setdefault("mounts", [])
    filtered = []
    removed = False
    for mount in mounts:
        if isinstance(mount, str):
            mount_name = _sanitize_mount_name(Path(mount).name)
            host = mount
        elif isinstance(mount, dict):
            host = mount.get("host") or mount.get("path")
            mount_name = _sanitize_mount_name(
                mount.get("name")
                if isinstance(mount.get("name"), str)
                else Path(host).name if isinstance(host, str) else ""
            )
        else:
            continue
        if mount_name == name:
            removed = True
        else:
            filtered.append(mount)
    if not removed:
        raise FileNotFoundError(f"Mount '{name}' does not exist")
    config["mounts"] = filtered
    _write_buildcrate_config(config)


def _source_directory_in_container(source: Path) -> str:
    config = _read_buildcrate_config()
    for mount in config.get("mounts", []):
        if isinstance(mount, str):
            host = mount
            name = Path(host).name
        elif isinstance(mount, dict):
            host = mount.get("host") or mount.get("path")
            name = mount.get("name")
        else:
            continue
        if not isinstance(host, str) or not host:
            continue
        host_path = Path(host).expanduser()
        if not host_path.is_absolute():
            host_path = get_crates_root() / host_path
        host_path = host_path.resolve()
        try:
            relative = source.relative_to(host_path)
        except ValueError:
            continue
        mount_name = _sanitize_mount_name(
            name if isinstance(name, str) and name else host_path.name
        )
        target = Path("/source") / mount_name
        if relative != Path("."):
            target /= relative
        return str(target)
    if str(source).startswith("/source/"):
        return str(source)
    return str(source)


def _project_crate(project: Path) -> Path:
    project_root = project.parent
    storage_link = project_root / ".crate"
    if storage_link.exists() or storage_link.is_symlink():
        try:
            return storage_link.resolve()
        except OSError:
            return storage_link
    return project_root / "crate"


def _initialize_project_layout(project: Path, *, relink: bool = False) -> None:
    crate = _project_crate(project)
    target = project.resolve() / ".crates" / "pipelines"
    link = crate / "pipelines"
    conf = crate / "conf"
    old_kits = conf / "kits.json"
    kits = crate / "kits.json"
    old_pipelines = conf / "pipelines"

    with _project_layout_lock:
        crate.mkdir(parents=True, exist_ok=True)
        has_old_kits = old_kits.exists() or old_kits.is_symlink()
        has_old_pipelines = old_pipelines.exists() or old_pipelines.is_symlink()
        if has_old_kits and (kits.exists() or kits.is_symlink()):
            raise ValueError(f"Both old and new kit catalogs exist: {old_kits}, {kits}")
        if link.is_symlink():
            if link.resolve() != target and not relink:
                raise ValueError(f"Project pipeline link points to a different target: {link}")
        elif link.exists():
            raise ValueError(f"Project pipeline path already exists and is not a symlink: {link}")
        if has_old_pipelines:
            if old_pipelines.is_symlink() or not old_pipelines.is_dir():
                raise ValueError(f"Legacy pipeline path is not a directory: {old_pipelines}")
            for entry in old_pipelines.iterdir():
                if (target / entry.name).exists() or (target / entry.name).is_symlink():
                    raise ValueError(f"Pipeline already exists at migration destination: {target / entry.name}")

        target.mkdir(parents=True, exist_ok=True)
        if has_old_kits:
            shutil.move(str(old_kits), str(kits))
        if has_old_pipelines:
            for entry in old_pipelines.iterdir():
                shutil.move(str(entry), str(target / entry.name))
            old_pipelines.rmdir()
        if conf.is_dir() and not any(conf.iterdir()):
            conf.rmdir()
        if link.is_symlink() and link.resolve() != target:
            temporary = crate / f".pipelines-{uuid.uuid4().hex}"
            try:
                temporary.symlink_to(target, target_is_directory=True)
                temporary.replace(link)
            finally:
                temporary.unlink(missing_ok=True)
        elif not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)


def get_directory_listing(path: str = "/") -> DirectoryListing:
    directory = Path(path).expanduser().resolve()
    if not directory.is_dir():
        raise FileNotFoundError(f"Directory does not exist: {path}")

    entries = []
    for child in directory.iterdir():
        if child.is_dir():
            entries.append(
                DirectoryEntry(
                    name=child.name,
                    path=str(child.resolve()),
                )
            )
    return DirectoryListing(
        path=str(directory),
        parent=str(directory.parent) if directory.parent != directory else None,
        entries=sorted(entries, key=lambda entry: entry.name.casefold()),
    )


def _project_directories(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(
        (
            project
            for project in root.iterdir()
            if (
                project.is_dir()
                and not project.is_symlink()
                and not project.name.startswith(".")
                and (
                    (project / "src").exists()
                    or (project / "src").is_symlink()
                    or (project / ".crate").exists()
                    or (project / ".crate").is_symlink()
                )
            )
        ),
        key=lambda project: project.name,
    )


def _validate_project_name(name: str) -> None:
    if (
        not name
        or name.startswith(".")
        or name in {".", ".."}
        or Path(name).name != name
    ):
        raise ValueError("Invalid project name")


def _update_project_config(
    name: str,
    source: Path | None,
) -> None:
    config = _read_buildcrate_config()
    projects = [
        project
        for project in config.setdefault("projects", [])
        if not (
            isinstance(project, dict)
            and project.get("name") == name
        )
    ]
    if source is not None:
        projects.append(
            {
                "name": name,
                "crate_directory": f"/crates/{name}",
                "source_directory": _source_directory_in_container(source),
            }
        )
    if projects:
        config["projects"] = projects
    else:
        config.pop("projects", None)
    _write_buildcrate_config(config)


def restore_projects() -> None:
    config = _read_buildcrate_config()
    projects_root = get_projects_root()
    crates_root = get_crates_root()
    with _project_management_lock:
        for entry in config.get("projects", []):
            if not isinstance(entry, dict):
                raise ValueError("Invalid project entry in buildcrate config")
            name = entry.get("name")
            source = entry.get("source_directory")
            if not isinstance(name, str) or not isinstance(source, str):
                raise ValueError("Project entry requires a name and source_directory")
            _validate_project_name(name)
            source_path = Path(source)
            if not source_path.is_absolute():
                raise ValueError(f"Project '{name}' source directory must be absolute")
            crate = crates_root / name
            if not crate.is_dir():
                raise ValueError(f"Project '{name}' storage directory is missing: {crate}")
            project = projects_root / name
            if project.is_symlink():
                raise ValueError(f"Project directory is a symlink: {project}")
            project.mkdir(parents=True, exist_ok=True)
            for link, target in ((project / ".crate", crate), (project / "src", source_path)):
                if link.is_symlink():
                    if link.resolve() != target.resolve():
                        raise ValueError(f"Project link points to a different target: {link}")
                elif link.exists():
                    raise ValueError(f"Project link already exists and is not a symlink: {link}")
                else:
                    link.symlink_to(target, target_is_directory=True)


def create_project(
    name: str,
    source_directory: str,
) -> ProjectStatus:
    _validate_project_name(name)
    if not source_directory.strip():
        raise ValueError("Source directory is required")

    source = Path(source_directory).expanduser().resolve()
    if not source.is_dir():
        raise FileNotFoundError(
            f"source directory does not exist: {source_directory}"
        )

    crates_root = get_crates_root()
    crates_root.mkdir(parents=True, exist_ok=True)
    if source == crates_root or crates_root in source.parents:
        raise ValueError("Source directory cannot be inside the crates storage")

    projects_root = get_projects_root()
    projects_root.mkdir(parents=True, exist_ok=True)
    project_root = projects_root / name
    storage_root = crates_root / name
    if storage_root.exists():
        raise FileExistsError(f"Project '{name}' already exists")
    if project_root.exists():
        raise FileExistsError(f"Project '{name}' already exists")

    with _project_management_lock:
        if storage_root.exists():
            raise FileExistsError(f"Project '{name}' already exists")
        if project_root.exists():
            raise FileExistsError(f"Project '{name}' already exists")
        project_root.mkdir()
        src = project_root / "src"
        storage_link = project_root / ".crate"
        crate = storage_root
        output = crate / "build"
        logs = crate / "logs"
        try:
            crate.mkdir(parents=True)
            storage_link.symlink_to(crate, target_is_directory=True)
            src.symlink_to(source, target_is_directory=True)
            _initialize_project_layout(src)
            output.mkdir()
            logs.mkdir()
            (crate / "history.json").write_text(
                json.dumps({"project": name, "builds": []}, indent=2) + "\n",
                encoding="utf-8",
            )
            _update_project_config(name, source)
            build_system = _build_system(src)
            kits = _available_kits(src, build_system)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            try:
                shutil.rmtree(project_root)
                shutil.rmtree(storage_root)
                _update_project_config(name, None)
            except OSError as cleanup_error:
                raise OSError(
                    f"Project creation failed: {exc}; "
                    f"cleanup failed: {cleanup_error}"
                ) from exc
            raise

        return ProjectStatus(
            name=name,
            configuration_directory=str(crate),
            source_directory=str(src),
            source_target=str(source),
            source_available=True,
            output_directory=str(output),
            build_system=build_system,
            buildable=bool(kits),
            kits=[kit.name for kit in kits],
            variants=_available_variants(build_system),
        )


def remove_project(name: str) -> None:
    _validate_project_name(name)

    projects_root = get_projects_root()
    project_root = projects_root / name
    if (
        not project_root.is_dir()
        or project_root.is_symlink()
        or project_root.parent != projects_root
    ):
        raise FileNotFoundError(f"Project '{name}' does not exist")

    with _project_management_lock:
        storage_link = project_root / ".crate"
        storage_root = get_crates_root() / name
        if storage_link.is_symlink():
            try:
                storage_target = storage_link.resolve()
            except OSError:
                storage_target = None
            if storage_target is not None and storage_target.parent == get_crates_root():
                storage_root = storage_target
        shutil.rmtree(project_root)
        if storage_root.is_dir() and storage_root.parent == get_crates_root():
            shutil.rmtree(storage_root)
        _update_project_config(name, None)


def update_project_source(name: str, source_directory: str) -> ProjectStatus:
    _validate_project_name(name)
    if not source_directory.strip():
        raise ValueError("Source directory is required")

    projects_root = get_projects_root()
    project_root = projects_root / name
    if (
        not project_root.is_dir()
        or project_root.is_symlink()
        or project_root.parent != projects_root
    ):
        raise FileNotFoundError(f"Project '{name}' does not exist")

    source = Path(source_directory).expanduser().resolve()
    if not source.is_dir():
        raise FileNotFoundError(
            f"source directory does not exist: {source_directory}"
        )
    crates_root = get_crates_root()
    if source == crates_root or crates_root in source.parents:
        raise ValueError("Source directory cannot be inside the crates storage")

    source_link = project_root / "src"
    if source_link.exists() and not source_link.is_symlink():
        raise ValueError("Project source entry is not a symlink")

    temporary_link = project_root / f".src-{uuid.uuid4().hex}"
    with _project_management_lock:
        try:
            temporary_link.symlink_to(source, target_is_directory=True)
            _initialize_project_layout(temporary_link, relink=True)
            temporary_link.replace(source_link)
            _update_project_config(name, source)
        except (OSError, ValueError):
            if temporary_link.is_symlink():
                temporary_link.unlink()
            raise

    project = next(
        (
            project
            for project in get_project_snapshot().projects
            if project.name == name
        ),
        None,
    )
    if project is None:
        raise RuntimeError(f"Could not load repaired project '{name}'")
    return project


def _build_system(project: Path) -> str | None:
    if (project / "CMakePresets.json").is_file() or (project / "CMakeLists.txt").is_file():
        return "cmake"
    if (project / "Makefile").is_file() or (project / "makefile").is_file():
        return "make"
    if (project / "meson.build").is_file():
        return "meson"
    return None


def _emcmake_path() -> str | None:
    return shutil.which("emcmake") or next(
        (
            path
            for path in (
                "/home/buildcrate/emsdk/upstream/emscripten/emcmake",
                "/home/buildcrate/emsdk-6.0.5/upstream/emscripten/emcmake",
            )
            if Path(path).is_file()
        ),
        None,
    )


def _compiler_version(executable: str | None) -> str | None:
    if not executable:
        return None
    try:
        result = subprocess.run(
            (executable, "--version"),
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = result.stdout or result.stderr
    match = re.search(r"\b\d+(?:\.\d+)+\b", output)
    if match:
        return match.group()
    match = re.search(r"\b\d+-(?:win32|win64)\b", output, re.IGNORECASE)
    return match.group().lower() if match else None


def _versioned_kit_name(name: str, compiler: str | None) -> str:
    version = _compiler_version(compiler)
    if not version:
        return name
    compiler_name = Path(compiler).name.removesuffix(".exe")
    return f"{name}-{compiler_name}-{version}"


def _emcc_path(emcmake: str | None) -> str | None:
    executable = shutil.which("emcc")
    if executable:
        return executable
    if emcmake:
        sibling = Path(emcmake).with_name("emcc")
        if sibling.is_file():
            return str(sibling)
    return None


def _default_kits() -> list[KitDefinition]:
    emcmake = _emcmake_path()
    gcc = shutil.which("gcc")
    mingw_gcc = shutil.which("x86_64-w64-mingw32-gcc")
    return [
        KitDefinition(
            name=_versioned_kit_name("linux", gcc),
            c_compiler=gcc,
            cxx_compiler=shutil.which("g++"),
        ),
        KitDefinition(
            name=_versioned_kit_name("windows", mingw_gcc),
            cmake_system_name="Windows",
            c_compiler=mingw_gcc,
            cxx_compiler=shutil.which("x86_64-w64-mingw32-g++"),
        ),
        KitDefinition(
            name=_versioned_kit_name("emscripten", _emcc_path(emcmake)),
            cmake_system_name="Emscripten",
            command_prefix=[emcmake] if emcmake else [],
        ),
    ]


def _write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(
        json.dumps(value, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _git_snapshot(project: Path) -> tuple[str | None, str | None, bool]:
    try:
        branch = subprocess.run(
            ["git", "-C", str(project), "branch", "--show-current"],
            check=False, capture_output=True, text=True, timeout=3,
        )
        commit = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "--short=12", "HEAD"],
            check=False, capture_output=True, text=True, timeout=3,
        )
        if commit.returncode != 0:
            return None, None, False
        status = subprocess.run(
            ["git", "-C", str(project), "status", "--porcelain", "--untracked-files=no"],
            check=False, capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None, False
    return (
        branch.stdout.strip() or None,
        commit.stdout.strip() or None,
        status.returncode == 0 and bool(status.stdout.strip()),
    )


def _output_snapshot(directory: Path) -> dict[str, tuple[int, int]]:
    result = {}
    if not directory.is_dir():
        return result
    try:
        for path in directory.rglob("*"):
            if path.is_file():
                stat = path.stat()
                result[str(path.relative_to(directory))] = (stat.st_mtime_ns, stat.st_size)
    except OSError as exc:
        logger.warning("Could not count build outputs in %s: %s", directory, exc)
    return result


def _changed_output_counts(
    directory: Path, initial: dict[str, tuple[int, int]],
) -> tuple[int, int]:
    current = _output_snapshot(directory)
    changed = [
        path for path, signature in current.items()
        if initial.get(path) != signature
    ]
    object_suffixes = (".o", ".obj")
    return len(changed), sum(path.lower().endswith(object_suffixes) for path in changed)


def _project_kits(project: Path, create: bool = True) -> list[KitDefinition]:
    _initialize_project_layout(project)
    kit_path = _project_crate(project) / "kits.json"
    if not kit_path.exists():
        if not create:
            return []
        _write_json(
            kit_path,
            {
                "kits": [
                    kit.model_dump(exclude_none=True)
                    for kit in _default_kits()
                ]
            },
        )
    with kit_path.open(encoding="utf-8") as kit_file:
        catalog = json.load(kit_file)
    return [KitDefinition.model_validate(item) for item in catalog["kits"]]


def _kit_available(kit: KitDefinition, build_system: str | None) -> bool:
    if not build_system:
        return False
    if build_system != "cmake":
        return (
            kit.name == "linux" or kit.name.startswith("linux-")
        ) and bool(shutil.which(build_system))
    required = [shutil.which("cmake")]
    if kit.c_compiler:
        required.append(shutil.which(kit.c_compiler))
    if kit.cxx_compiler:
        required.append(shutil.which(kit.cxx_compiler))
    if kit.command_prefix:
        required.extend(
            shutil.which(part) or (part if Path(part).is_file() else None)
            for part in kit.command_prefix
        )
    return all(required)


def _available_kits(
    project: Path,
    build_system: str | None,
) -> list[KitDefinition]:
    return [
        kit
        for kit in _project_kits(project)
        if _kit_available(kit, build_system)
    ]


def _available_variants(build_system: str | None) -> list[str]:
    if build_system in {"cmake", "meson"}:
        return ["Debug", "Release", "RelWithDebInfo", "MinSizeRel"]
    if build_system == "make":
        return ["Debug", "Release"]
    return []


def get_project_snapshot() -> ProjectSnapshot:
    projects_root = get_projects_root()
    projects = []
    project_roots = _project_directories(projects_root)
    legacy_root = projects_root / ".crates"
    if not project_roots and legacy_root.is_dir():
        project_roots = _project_directories(legacy_root)
    for project_root in project_roots:
        source = project_root / "src"
        source_is_symlink = source.is_symlink()
        source_available = source.is_dir()
        source_target = (
            os.readlink(source)
            if source_is_symlink
            else str(source.resolve())
        )
        crate = _project_crate(source)
        configuration = crate
        output = crate / "build"
        build_system = _build_system(source) if source_available else None
        if not source_available:
            kits = []
            configuration_error = (
                f"Source symlink target is unavailable: {source_target}"
                if source_is_symlink
                else "Project source directory is missing"
            )
        else:
            try:
                configuration.mkdir(parents=True, exist_ok=True)
                output.mkdir(parents=True, exist_ok=True)
                kits = _available_kits(source, build_system)
                configuration_error = None
            except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                kits = []
                configuration_error = f"Could not load project configuration: {exc}"
        git_branch, git_commit, git_dirty = (
            _git_snapshot(source) if source_available else (None, None, False)
        )
        try:
            configuration.mkdir(parents=True, exist_ok=True)
            output.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            if configuration_error is None:
                configuration_error = f"Could not initialize project state: {exc}"
        projects.append(
            ProjectStatus(
                name=project_root.name,
                configuration_directory=str(configuration),
                source_directory=str(source),
                source_target=source_target,
                source_available=source_available,
                output_directory=str(output),
                build_system=build_system,
                buildable=bool(kits),
                kits=[kit.name for kit in kits],
                variants=_available_variants(build_system),
                git_branch=git_branch,
                git_commit=git_commit,
                git_dirty=git_dirty,
                configuration_error=configuration_error,
            )
        )

    return ProjectSnapshot(
        generated_at=datetime.now(timezone.utc),
        projects_root=str(get_projects_root()),
        projects=projects,
    )


def _resolve_project(name: str) -> Path | None:
    try:
        _validate_project_name(name)
    except ValueError:
        return None
    projects_root = get_projects_root()
    project_root = projects_root / name
    if project_root.parent == projects_root:
        source = project_root / "src"
        if source.is_dir():
            return source
    legacy_root = projects_root / ".crates"
    project_root = legacy_root / name
    if project_root.parent != legacy_root:
        return None
    source = project_root / "src"
    return source if source.is_dir() else None


def _commands_for(
    build_system: str,
    project: Path,
    output: Path,
    kit: KitDefinition,
    variant: str,
    target: str = "all",
) -> list[list[str]]:
    if build_system == "cmake":
        base_command = [
            "cmake",
            "-S",
            str(project),
            "-B",
            str(output),
            f"-DCMAKE_BUILD_TYPE={variant}",
            f"-DCMAKE_INSTALL_PREFIX={output}",
        ]
        if kit.cmake_system_name:
            base_command.append(f"-DCMAKE_SYSTEM_NAME={kit.cmake_system_name}")
        if kit.c_compiler:
            base_command.extend([
                f"-DCMAKE_C_COMPILER={kit.c_compiler}",
            ])
        if kit.cxx_compiler:
            base_command.append(f"-DCMAKE_CXX_COMPILER={kit.cxx_compiler}")
        if kit.command_prefix:
            base_command[:0] = kit.command_prefix
        return [base_command]
    if build_system == "make":
        if kit.name != "linux" and not kit.name.startswith("linux-"):
            return []
        command = [
            "make",
            "-C",
            str(project),
            f"BUILD_DIR={output}",
            f"PROFILE={variant}",
        ]
        if target != "all":
            command.append(target)
        return [command]
    if build_system == "meson":
        if kit.name != "linux" and not kit.name.startswith("linux-"):
            return []
        return [["meson", "setup", str(output), str(project), f"--buildtype={variant.lower()}"]]
    return []


def _follow_up_command(
    build_system: str,
    output: Path,
    target: str,
) -> list[str] | None:
    if build_system == "cmake":
        command = ["cmake", "--build", str(output), "--parallel"]
        if target != "all":
            command.extend(["--target", target])
        return command
    if build_system == "meson":
        command = ["meson", "compile", "-C", str(output)]
        if target != "all":
            command.append(target)
        return command
    return None


def _ctest_command(output: Path, report: str | Path) -> list[str]:
    return [
        "ctest",
        "--test-dir",
        str(output),
        "--output-on-failure",
        "--output-junit",
        str(report),
    ]


def _append_log(record: _BuildRecord, text: str) -> None:
    if not text:
        return
    with record.lock:
        with record.log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(text)
            log_file.flush()
        _write_json(
            record.log_path.with_suffix(".json"),
            {
                "job": record.job.model_dump(mode="json")
            },
        )


def _link_compile_commands(project: Path, output: Path) -> bool:
    database = output / "compile_commands.json"
    if not database.is_file():
        return False
    link = project / "compile_commands.json"
    target = database.resolve()
    with _compile_commands_lock:
        if link.is_symlink():
            temporary = link.with_name(f".compile_commands.{uuid.uuid4().hex}.tmp")
            temporary.symlink_to(target)
            try:
                temporary.replace(link)
            finally:
                temporary.unlink(missing_ok=True)
        else:
            link.symlink_to(target)
    return True


def _run_job(record: _BuildRecord) -> None:
    with record.lock:
        record.started_at = datetime.now(timezone.utc)
        record.job.status = "running"
        commands = record.job.commands.copy()

    return_code = 0
    for command_index, command in enumerate(commands):
        with record.lock:
            record.job.commands = commands[: command_index + 1]
        _append_log(record, f"$ {' '.join(command)}\n")
        try:
            timed_out = threading.Event()
            with subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                pass_fds=(record.queue_lock_fd,),
            ) as process:
                assert process.stdout is not None

                def stop_timed_out_process() -> None:
                    timed_out.set()
                    process.kill()

                timeout = threading.Timer(
                    BUILD_TIMEOUT_SECONDS,
                    stop_timed_out_process,
                )
                timeout.start()
                try:
                    for line in process.stdout:
                        _append_log(record, line)
                    return_code = process.wait()
                finally:
                    timeout.cancel()
                if timed_out.is_set():
                    _append_log(record, "Build timed out.\n")
                    return_code = 124
        except OSError as exc:
            _append_log(record, f"Could not start command: {exc}\n")
            return_code = 1

        if return_code != 0:
            break

        if command_index == 0:
            follow_up = _follow_up_command(
                record.build_system,
                record.output_directory,
                record.job.target,
            )
            if follow_up is not None:
                commands.append(follow_up)
                if record.job.run_tests and record.build_system == "cmake":
                    commands.append([
                        "cmake",
                        "--build",
                        str(record.output_directory),
                        "--parallel",
                    ])
                    commands.append(_ctest_command(
                        record.output_directory,
                        record.log_path.with_name(
                            f"{record.job.id}-tests.xml"
                        ),
                    ))

    try:
        if _link_compile_commands(record.project_directory, record.output_directory):
            _append_log(record, "Updated source compile_commands.json symlink.\n")
    except OSError as exc:
        _append_log(record, f"Could not link source compile_commands.json: {exc}\n")

    with record.lock:
        record.job.return_code = return_code
        record.job.status = "succeeded" if return_code == 0 else "failed"
        record.job.finished_at = datetime.now(timezone.utc)
    try:
        _append_build_history(record)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _append_log(record, f"Could not save build history: {exc}\n")
        with record.lock:
            record.job.return_code = 1
            record.job.status = "failed"
    with record.lock:
        _write_json(
            record.log_path.with_suffix(".json"),
            {"job": record.job.model_dump(mode="json")},
        )


def _append_build_history(record: _BuildRecord) -> None:
    with record.lock:
        job = record.job.model_copy(deep=True)
        test_report = record.log_path.with_name(f"{job.id}-tests.xml")
        tests = _read_test_summary(test_report) if test_report.exists() else None
    if job.finished_at is None:
        raise ValueError("Cannot record a build that has not finished")
    files_built, objects_built = _changed_output_counts(
        record.output_directory, record.initial_outputs
    )

    entry = BuildHistoryEntry(
        id=job.id,
        kit=job.kit,
        variant=job.variant,
        target=job.target,
        run_tests=job.run_tests,
        status=job.status if job.status in {"succeeded", "failed"} else "failed",
        return_code=job.return_code,
        started_at=record.started_at or job.created_at,
        finished_at=job.finished_at,
        duration_seconds=max(
            (job.finished_at - (record.started_at or job.created_at)).total_seconds(),
            0.0,
        ),
        tests=tests,
        git_branch=record.git_branch,
        git_commit=record.git_commit,
        files_built=files_built,
        objects_built=objects_built,
    )
    history_path = _project_crate(record.project_directory) / "history.json"
    with _history_lock:
        if history_path.exists():
            payload = json.loads(history_path.read_text(encoding="utf-8"))
            existing = [
                BuildHistoryEntry.model_validate(item)
                for item in payload.get("builds", [])
            ]
        else:
            existing = []
        existing.append(entry)
        _write_json(
            history_path,
            {
                "project": record.job.project,
                "builds": [
                    item.model_dump(mode="json") for item in existing
                ],
            },
        )


def start_project_build(
    name: str,
    kit: str,
    variant: str,
    target: str = "all",
    run_tests: bool = False,
) -> BuildJob | None:
    project = _resolve_project(name)
    if project is None:
        return None

    crate = _project_crate(project)
    logs = crate / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    output = crate / "build" / kit / variant
    output.mkdir(parents=True, exist_ok=True)
    build_system = _build_system(project)
    kit_definition = next(
        (
            candidate
            for candidate in _available_kits(project, build_system)
            if candidate.name == kit
        ),
        None,
    )
    commands = _commands_for(
        build_system or "",
        project,
        output,
        kit_definition,
        variant,
        target,
    ) if kit_definition else []
    now = datetime.now(timezone.utc)
    git_branch, git_commit, _ = _git_snapshot(project)
    queue = get_build_queue(get_crates_root())
    job = BuildJob(
        id=str(uuid.uuid4()),
        project=name,
        kit=kit,
        variant=variant,
        target=target,
        run_tests=run_tests,
        status="queued",
        output_directory=str(output),
        commands=commands,
        return_code=None,
        created_at=now,
        finished_at=None,
    )
    record = _BuildRecord(
        job=job,
        project_directory=project,
        output_directory=output,
        build_system=build_system or "",
        log_path=logs / f"{job.id}.log",
        queue_lock_fd=queue.lock_fd,
        git_branch=git_branch,
        git_commit=git_commit,
        initial_outputs=_output_snapshot(output),
    )
    _append_log(record, f"Queued {kit}/{variant} build for {name} target {target}.\n")
    with _build_records_lock:
        _build_records[job.id] = record
    def fail_build(exc: Exception) -> None:
        with record.lock:
            record.job.status = "failed"
            record.job.return_code = 1
            record.job.finished_at = datetime.now(timezone.utc)
        _append_log(record, f"Build failed: {exc}\n")
        try:
            _append_build_history(record)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            _append_log(record, f"Could not save build history: {exc}\n")

    def run_build() -> Literal["succeeded", "failed"]:
        if commands:
            _run_job(record)
        else:
            fail_build(ValueError("No supported build system found"))
        with record.lock:
            return "succeeded" if record.job.status == "succeeded" else "failed"

    try:
        queue.submit(
            QueueEntry(
                id=job.id, project=name, kind="build",
                description=f"{kit} / {variant} / {target}",
                status="queued", submitted_at=now,
                git_branch=git_branch, git_commit=git_commit,
            ),
            run_build, fail_build, record.queue_finished.set,
        )
    except (OSError, sqlite3.Error) as exc:
        fail_build(exc)
        record.queue_finished.set()
        raise
    with record.lock:
        return job.model_copy(deep=True)


def get_project_build_history(name: str) -> BuildHistory | None:
    project = _resolve_project(name)
    if project is None:
        return None
    history_path = _project_crate(project) / "history.json"
    if not history_path.exists():
        return BuildHistory(project=name, builds=[])

    payload = json.loads(history_path.read_text(encoding="utf-8"))
    builds = [
        BuildHistoryEntry.model_validate(item)
        for item in payload.get("builds", [])
    ]
    return BuildHistory(project=name, builds=builds)


def get_project_build_options(
    name: str,
    kit: str | None = None,
    variant: str | None = None,
) -> ProjectBuildOptions | None:
    project = _resolve_project(name)
    if project is None:
        return None
    build_system = _build_system(project)
    try:
        kit_definitions = _available_kits(project, build_system)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return ProjectBuildOptions(
            kits=[],
            variants=[],
            targets=["all"],
            selected_kit="",
            selected_variant="",
            error=f"Could not load project configuration: {exc}",
        )
    kits = [candidate.name for candidate in kit_definitions]
    variants = _available_variants(build_system)
    selected_kit = kit if kit in kits else (kits[0] if kits else "")
    selected_variant = (
        variant if variant in variants else (variants[0] if variants else "")
    )
    selected_definition = next(
        (
            candidate
            for candidate in kit_definitions
            if candidate.name == selected_kit
        ),
        None,
    )
    targets: list[str] = ["all"]
    error = None
    if build_system == "cmake" and selected_kit and selected_variant:
        with tempfile.TemporaryDirectory(prefix="buildcrate-targets-") as directory:
            output = Path(directory)
            commands = _commands_for(
                build_system, project, output, selected_definition, selected_variant,
            ) if selected_definition else []
            if commands:
                try:
                    configure = subprocess.run(
                        commands[0],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=BUILD_TIMEOUT_SECONDS,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    configure = None
                    error = str(exc)
                if configure is not None and configure.returncode == 0:
                    try:
                        targets_result = subprocess.run(
                            ["cmake", "--build", str(output), "--target", "help"],
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=BUILD_TIMEOUT_SECONDS,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        targets_result = None
                        error = str(exc)
                    if targets_result is not None:
                        parsed_targets = [
                            line.removeprefix("... ").split(maxsplit=1)[0]
                            for line in targets_result.stdout.splitlines()
                            if line.startswith("... ")
                        ]
                        targets.extend(
                            target
                            for target in parsed_targets
                            if target not in targets
                            and target
                            not in {"clean", "depend", "edit_cache", "rebuild_cache"}
                            and not target.endswith(".o")
                        )
                        if targets_result.returncode != 0:
                            error = targets_result.stderr or "Could not list CMake targets"
                elif configure is not None:
                    error = configure.stderr or configure.stdout or "CMake configure failed"
    return ProjectBuildOptions(
        kits=kits,
        variants=variants,
        targets=targets,
        selected_kit=selected_kit,
        selected_variant=selected_variant,
        error=error,
    )


def _resolve_output_root(project_name: str) -> Path | None:
    try:
        _validate_project_name(project_name)
    except ValueError:
        return None

    projects_root = get_projects_root()
    project_root = projects_root / project_name
    legacy_root = projects_root / ".crates" / project_name
    for candidate in (project_root, legacy_root):
        if (
            candidate.is_dir()
            and not candidate.is_symlink()
            and candidate.parent in (projects_root, projects_root / ".crates")
        ):
            return (_project_crate(candidate / "src") / "build").resolve()
    return None


def get_output_listing(project_name: str, relative_path: str = "") -> OutputListing | None:
    project_output = _resolve_output_root(project_name)
    if project_output is None:
        return None
    requested = (project_output / relative_path).resolve()
    if requested != project_output and project_output not in requested.parents:
        return None
    if not requested.is_dir():
        return None

    entries = []
    for item in sorted(requested.iterdir(), key=lambda path: (not path.is_dir(), path.name)):
        entries.append(
            OutputEntry(
                name=item.name,
                path=str(item.relative_to(project_output)),
                directory=item.is_dir(),
                size=None if item.is_dir() else item.stat().st_size,
            )
        )
    return OutputListing(
        project=project_name,
        path="" if requested == project_output else str(requested.relative_to(project_output)),
        entries=entries,
    )


def get_output_file(project_name: str, relative_path: str) -> Path | None:
    root = _resolve_output_root(project_name)
    if root is None:
        return None
    file = (root / relative_path).resolve()
    if root not in file.parents or not file.is_file():
        return None
    return file


def create_output_archive(
    project_name: str,
    relative_path: str,
    archive_path: Path,
) -> str | None:
    root = _resolve_output_root(project_name)
    if root is None:
        return None
    directory = (root / relative_path).resolve()
    if (
        (directory != root and root not in directory.parents)
        or not directory.is_dir()
    ):
        return None

    archive_name = project_name if directory == root else directory.name
    with zipfile.ZipFile(
        archive_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
    ) as archive:
        archive.write(directory, arcname=archive_name)
        for current_directory, child_directories, files in os.walk(directory):
            current = Path(current_directory)
            child_directories[:] = sorted(
                name
                for name in child_directories
                if not (current / name).is_symlink()
            )
            for child_directory in child_directories:
                child = current / child_directory
                resolved = child.resolve()
                if directory in resolved.parents:
                    archive.write(
                        child,
                        arcname=(
                            Path(archive_name) / child.relative_to(directory)
                        ).as_posix(),
                    )
            for file_name in sorted(files):
                file = current / file_name
                if file.is_symlink():
                    continue
                resolved = file.resolve()
                if directory in resolved.parents:
                    archive.write(
                        file,
                        arcname=(
                            Path(archive_name) / file.relative_to(directory)
                        ).as_posix(),
                    )
    return archive_name


def get_build_log(build_id: str, offset: int = 0) -> BuildLog | None:
    try:
        uuid.UUID(build_id)
    except ValueError:
        return None
    with _build_records_lock:
        record = _build_records.get(build_id)
    if record is not None:
        with record.lock:
            job = record.job.model_copy(deep=True)
            log_path = record.log_path
    else:
        root = get_crates_root()
        matches = list(root.glob(f"*/logs/{build_id}.json"))
        matches.extend(root.glob(f"*/crate/logs/{build_id}.json"))
        if len(matches) != 1:
            return None
        metadata = json.loads(matches[0].read_text(encoding="utf-8"))
        job = BuildJob.model_validate(metadata["job"])
        log_path = matches[0].with_suffix(".log")
        if job.status in ("queued", "running"):
            job.status = "interrupted"
            job.finished_at = datetime.now(timezone.utc)

    if not log_path.exists():
        return None
    data = log_path.read_bytes()
    safe_offset = min(max(offset, 0), len(data))
    test_report = log_path.with_name(f"{job.id}-tests.xml")
    tests = _read_test_summary(test_report) if test_report.exists() else None
    return BuildLog(
        id=job.id,
        status=job.status,
        log=data[safe_offset:].decode("utf-8", errors="replace"),
        offset=safe_offset,
        next_offset=len(data),
        finished=job.finished_at is not None and (record is None or record.queue_finished.is_set()),
        return_code=job.return_code,
        tests=tests,
    )


def _read_test_summary(path: Path) -> TestSummary | None:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None

    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        return None
    total = sum(int(suite.get("tests", "0")) for suite in suites)
    failed = sum(int(suite.get("failures", "0")) for suite in suites)
    failed += sum(int(suite.get("errors", "0")) for suite in suites)
    skipped = sum(int(suite.get("skipped", "0")) for suite in suites)
    duration = sum(float(suite.get("time", "0")) for suite in suites)
    return TestSummary(
        total=total,
        passed=max(total - failed - skipped, 0),
        failed=failed,
        skipped=skipped,
        duration=duration,
    )


