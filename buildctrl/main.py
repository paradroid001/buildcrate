from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from .api import router as api_router
from .dashboard import router as dashboard_router
from .projects import restore_projects


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    restore_projects()
    yield


app = FastAPI(title="Buildcrate", version="0.1.0", lifespan=lifespan)
app.mount(
    "/static",
    StaticFiles(directory=Path(__file__).with_name("static")),
    name="static",
)
app.include_router(api_router)
app.include_router(dashboard_router)


@app.get("/", include_in_schema=False)
def read_root() -> RedirectResponse:
    return RedirectResponse(url="/dashboard/")