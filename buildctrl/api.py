from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import FileResponse

from .pipelines import (
    PipelineDefinition,
    PipelineRequest,
    PipelineRun,
    PipelineStageSuggestion,
    StageLog,
    get_pipeline_run,
    get_pipeline,
    get_stage_log,
    get_pipeline_suggestions,
    list_pipeline_runs,
    list_pipelines,
    pipeline_build_history,
    save_pipeline,
    start_pipeline,
)
from .projects import (
    BuildJob,
    BuildHistory,
    BuildLog,
    BuildRequest,
    CreateProjectRequest,
    DirectoryListing,
    MountRequest,
    MountStatus,
    OutputListing,
    ProjectBuildOptions,
    ProjectStatus,
    ProjectSnapshot,
    UpdateProjectSourceRequest,
    create_project,
    get_directory_listing,
    get_build_log,
    get_output_listing,
    get_output_file,
    add_mount,
    get_mounts,
    get_project_build_options,
    get_project_build_history,
    get_project_snapshot,
    remove_project,
    remove_mount,
    start_project_build,
    update_project_source,
)
from .tooling import ToolSnapshot, get_tool_snapshot


router = APIRouter(prefix="/api", tags=["api"])


@router.get("/", response_model=ToolSnapshot)
@router.get("/tools", response_model=ToolSnapshot, include_in_schema=False)
def read_tools() -> ToolSnapshot:
    return get_tool_snapshot()


@router.get("/projects", response_model=ProjectSnapshot)
def read_projects() -> ProjectSnapshot:
    return get_project_snapshot()


@router.get("/projects/{name}/pipelines", response_model=list[str])
def read_pipelines(name: str) -> list[str]:
    try:
        return list_pipelines(name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/projects/{name}/pipeline-suggestions",
    response_model=list[PipelineStageSuggestion],
)
def read_pipeline_suggestions(
    name: str,
    kit: str,
    variant: str,
    target: str = "all",
) -> list[PipelineStageSuggestion]:
    try:
        return get_pipeline_suggestions(name, kit, variant, target)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{name}/pipelines/{pipeline}", response_model=PipelineDefinition, response_model_exclude_unset=True)
def read_pipeline(name: str, pipeline: str) -> PipelineDefinition:
    try:
        return get_pipeline(name, pipeline)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/projects/{name}/pipelines/{pipeline}", response_model=PipelineDefinition, response_model_exclude_unset=True, status_code=201)
@router.put("/projects/{name}/pipelines/{pipeline}", response_model=PipelineDefinition, response_model_exclude_unset=True)
def write_pipeline(name: str, pipeline: str, definition: PipelineDefinition, request: Request) -> PipelineDefinition:
    try:
        save_pipeline(name, pipeline, definition, create=request.method == "POST")
        return definition
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail="Pipeline already exists") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{name}/pipeline-runs", response_model=list[PipelineRun])
def read_pipeline_runs(name: str) -> list[PipelineRun]:
    try:
        return list_pipeline_runs(name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/projects/{name}/pipeline-runs", response_model=PipelineRun, status_code=202)
def create_pipeline_run(name: str, request: PipelineRequest) -> PipelineRun:
    try:
        return start_pipeline(name, request.pipeline, request.kit, request.variant)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{name}/pipeline-runs/{run_id}", response_model=PipelineRun)
def read_pipeline_run(name: str, run_id: str) -> PipelineRun:
    try:
        return get_pipeline_run(name, run_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{name}/pipeline-runs/{run_id}/stages/{index}/log", response_model=StageLog)
def read_pipeline_stage_log(
    name: str, run_id: str, index: int, offset: int = Query(default=0, ge=0),
) -> StageLog:
    try:
        return get_stage_log(name, run_id, index, offset)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/directories", response_model=DirectoryListing)
def read_directories(path: str = "/") -> DirectoryListing:
    try:
        return get_directory_listing(path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/mounts", response_model=list[MountStatus])
def read_mounts() -> list[MountStatus]:
    try:
        return get_mounts()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/mounts", response_model=MountStatus, status_code=status.HTTP_201_CREATED)
def add_source_mount(request: MountRequest) -> MountStatus:
    try:
        return add_mount(request.host, request.name)
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/mounts/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_source_mount(name: str) -> None:
    try:
        remove_mount(name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/projects",
    response_model=ProjectStatus,
    status_code=status.HTTP_201_CREATED,
)
def add_project(request: CreateProjectRequest) -> ProjectStatus:
    try:
        return create_project(
            name=request.name,
            source_directory=request.source_directory,
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/projects/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project(name: str) -> None:
    try:
        remove_project(name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/projects/{name}/source", response_model=ProjectStatus)
def change_project_source(
    name: str,
    request: UpdateProjectSourceRequest,
) -> ProjectStatus:
    try:
        return update_project_source(name, request.source_directory)
    except FileNotFoundError as exc:
        status_code = 404 if str(exc).startswith("Project ") else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/projects/{name}/build",
    response_model=BuildJob,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_project_build(name: str, request: BuildRequest) -> BuildJob:
    options = get_project_build_options(name, request.kit, request.variant)
    if options is None:
        raise HTTPException(status_code=404, detail="Project not found")
    if request.kit not in options.kits:
        raise HTTPException(status_code=400, detail="Requested kit is not available")
    if request.variant not in options.variants:
        raise HTTPException(status_code=400, detail="Requested variant is not available")
    if request.target not in options.targets:
        raise HTTPException(status_code=400, detail="Requested target is not available")
    job = start_project_build(
        name,
        request.kit,
        request.variant,
        request.target,
        request.run_tests,
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return job


@router.get("/logs/{build_id}", response_model=BuildLog)
@router.get("/builds/{build_id}/log", response_model=BuildLog, include_in_schema=False)
def read_build_log(
    build_id: str,
    offset: int = Query(default=0, ge=0),
) -> BuildLog:
    log = get_build_log(build_id, offset)
    if log is None:
        raise HTTPException(status_code=404, detail="Build job not found")
    return log


@router.get("/projects/{name}/options", response_model=ProjectBuildOptions)
def read_project_build_options(
    name: str,
    kit: str | None = None,
    variant: str | None = None,
) -> ProjectBuildOptions:
    options = get_project_build_options(name, kit, variant)
    if options is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return options


@router.get("/projects/{name}/history", response_model=BuildHistory)
def read_project_build_history(name: str) -> BuildHistory:
    history = get_project_build_history(name)
    if history is None:
        raise HTTPException(status_code=404, detail="Project not found")
    history.builds.extend(pipeline_build_history(name))
    history.builds.sort(key=lambda build: build.finished_at)
    return history


@router.get("/projects/{name}/outputs", response_model=OutputListing)
def read_project_outputs(name: str, path: str = "") -> OutputListing:
    listing = get_output_listing(name, path)
    if listing is None:
        raise HTTPException(status_code=404, detail="Output directory not found")
    return listing


@router.get("/projects/{name}/outputs/file", response_class=FileResponse)
def read_project_output_file(name: str, path: str) -> FileResponse:
    file = get_output_file(name, path)
    if file is None:
        raise HTTPException(status_code=404, detail="Output file not found")
    return FileResponse(
        file,
        media_type="application/octet-stream",
        headers={"X-Buildcrate-Mode": str(file.stat().st_mode & 0o777)},
    )
