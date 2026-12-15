## BUILDCRATE
A collection of build tools and a build dashboard

## Building the container
```
cd <buildcrate directory>
docker build -t buildcrate -f docker/Dockerfile .
```

For the smaller Debian Bookworm-based multi-stage image:

```sh
docker build -t buildcrate-slim -f docker/Dockerfile_slim .
```

The slim image retains the Buildctrl build toolchains but downloads and stages
them outside the final layer and removes package metadata, documentation, and
language/tool caches.

This devcontainer contains build tools - gcc, cmake, and others, to be used by other projects. These projects would mount their source code into the container and use FastAPI endpoints to configure project properties and build parameters and configure workflows to be able to run builds via cmake, make, and other build tools for various platforms.

The FastAPI build bridge source is in `buildctrl`. JSON endpoints are under `/api/`, and dashboard pages are under `/dashboard/`.

`GET /api/` returns the current tool snapshot as JSON. `GET /dashboard/` renders the same snapshot as a lightweight Jinja HTML dashboard. The snapshot covers compilation, build, documentation, and runtime-testing tools.

Tools and additional installation roots are configured in `buildctrl/tool_catalog.json`. Availability is refreshed on each request, and an alternate catalog can be selected with `BUILDCTRL_TOOL_CATALOG`. Extra colon-separated search directories can be supplied through `BUILDCTRL_TOOL_SEARCH_PATH`.

Start a standalone container using the host-side launcher:

```sh
python3 buildctrl/container_setup.py run --crates-root /absolute/path/to/storage --name buildcrate
```

The launcher uses the `buildcrate` image and publishes port 8000 on localhost. Use
`--image buildcrate-slim` to select the slim image; `CRATES_ROOT` can be set
instead of passing `--crates-root`. The storage directory must already exist.
The optional `--name` makes the container easy to identify for VS Code attachment.
To open an existing running container as a VS Code dev environment, use:

```sh
python3 buildctrl/container_setup.py attach buildcrate --workspace-folder /projects
```

The container argument accepts a Docker container name or ID. Add
`--reuse-window` to open it in the active VS Code window. The
`--workspace-folder` argument selects an existing directory inside the container
for VS Code to open:

```sh
python3 buildctrl/container_setup.py attach buildcrate --workspace-folder /projects/example
```
The devcontainer initialization similarly uses host `CRATES_ROOT`, or prompts
for a directory when available, and requires Docker Compose. Build the image
once after updating Buildcrate's application or startup code.

Both startup paths create `buildcrate_config.json` in storage if absent. Its
`mounts` array accepts host directory strings or objects such as
`{"host": "/absolute/path/to/source", "name": "example"}` (also `path`
instead of `host`). Names default to the directory basename and are sanitized
for use below `/source`. Relative host paths are resolved against the storage
directory. Storage is mounted at `/crates`; configured sources are
mounted at `/source/<name>`. After changing mounts, stop the standalone container
and run the same launcher command again. It rereads the configuration and creates
a container using the existing image; no image rebuild is needed.
The image checks these mounts before starting its command. For other container
launchers, supply the same bind mounts explicitly; a running container cannot
create arbitrary host bind mounts itself.
Additional source mounts can be added or removed from the dashboard under
**Source mounts**. The dashboard saves host paths unchanged without checking
them against the container's filesystem. The host-side launcher validates the
directories when creating the container. Recreate the container using the
launcher or reopen the devcontainer to apply mount changes. Docker cannot change
an existing container's bind mounts, so `docker restart` alone is not sufficient.

Buildcrate stores persistent project state under `/crates/<project>`. It also creates `/projects/<project>`, with `.crate` symlinked to the persistent directory and `src` symlinked to the selected directory below `/source`. These project links are restored from the configuration whenever the container starts, before its command runs, and when the application starts outside the container. Links can be restored even if a source directory is unavailable.

If projects are missing after a restart, ensure the container was created from an
image built with the current startup code. Rebuild the selected image using the
commands above, then recreate the standalone container or use **Dev Containers:
Rebuild Container**. Restarting an existing container does not update its image. In a devcontainer
with this repository mounted, links can also be restored for the current session:

```sh
cd /workspaces/buildcrate
python3 -c 'from buildctrl.projects import restore_projects; restore_projects()'
```

`GET /api/projects` lists managed projects and their available kits and variants. Kit-to-compiler mappings are stored in `/crates/<project>/conf/kits.json` and recreated from detected defaults when absent. Automatically generated kit names include the detected compiler name and version. `GET /api/projects/<project>/options?kit=<kit>&variant=<variant>` configures the kit and variant and returns available CMake targets. `POST /api/projects/<project>/build` starts a background build with a kit, variant, and target. Build artifacts are stored under `/crates/<project>/bin/<kit>/<variant>`, logs under `/crates/<project>/logs`, and build history under `/crates/<project>/history.json`. Poll `GET /api/logs/<job>?offset=<bytes>` for incremental output and completion status.

`POST /api/projects` requires a name and source directory, for example `{"name":"example","source_directory":"/source/example"}`. It creates `/projects/example` and `/crates/example`, including `conf`, `bin`, `logs`, and `history.json`, links `/projects/example/src` to the selected source directory, and links `/projects/example/.crate` to persistent state. It also records the project name and container paths in the `projects` array in `buildcrate_config.json`. If a mount changes and the source link becomes invalid, the dashboard flags the project and allows a replacement source directory to be selected. `PATCH /api/projects/<project>/source` accepts `{"source_directory":"/source/new/path"}` and atomically updates the link. `DELETE /api/projects/<project>` removes the project links, config entry, and persistent state directory, while leaving the external source directory untouched.
