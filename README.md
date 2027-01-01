## BUILDCRATE
A collection of build tools and a build dashboard

## VS Code Buildcrate extension

The [VS Code Buildcrate extension](vscode-buildcrate/) provides project, kit, variant, and build-target selectors, streamed builds, container Run/Debug actions, and separate local host execution from mounted or downloaded build outputs. See its README for development and configuration instructions.

The full and slim container images install Node.js, npm, npx, TypeScript, and
VSCE, and compile the extension during the image build. The resulting VSIX is
available from the dashboard **Setup** tab or
`/dashboard/downloads/buildcrate-tools.vsix`.

The extension runs on the desktop host, including in an attached container.
After changing its source, run `bash .devcontainer/install-buildcrate-extension.sh`
on the host and reload the VS Code window. The dev container's automatic
installation does not update the host copy.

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

`GET /api/` returns the current tool snapshot as JSON. `GET /dashboard/` renders the same snapshot as a lightweight Jinja HTML dashboard. The dashboard groups live status, projects, toolchain details, and environment setup into keyboard-accessible tabs. The snapshot covers compilation, build, documentation, and runtime-testing tools.

The project output browser supports file inspection and downloads ZIP archives for the current folder or any listed subfolder. ZIP downloads require browser confirmation to reduce accidental transfers of large output trees. Direct archive downloads use `GET /api/projects/{name}/outputs/zip?path={folder}`.

The dashboard also shows the ten latest completed builds and pipeline runs across projects on a timeline, refreshed every 30 seconds. Point tooltips and collapsible tables provide timing, Git revision, branch, status, and counts of changed output files and compiler objects. Host CPU and memory usage are sampled every 10 seconds from `GET /api/system/resources`; the chart retains up to 10 minutes in the open browser tab and starts over on reload. These are host-wide Linux `/proc` figures, not container-limit usage.

Build and pipeline submissions through the API share a single FIFO queue, with one submission running at a time across all projects and clients. The dashboard refreshes active queue and completed queue timelines every three seconds, with detailed submissions available in collapsible tables; `GET /api/queue` exposes the same data. Queue history is stored under the crates root in `build-queue.sqlite3`. On controller restart, unfinished submissions are marked interrupted rather than automatically rerun. The queue is owned by one controller process per crates root; additional controllers cannot submit work. Child build processes inherit the queue lock, so a replacement controller must wait for surviving children to exit before accepting work. Commands launched independently through SSH or VS Code terminals are not managed by the queue.

Tools and additional installation roots are configured in `buildctrl/tool_catalog.json`. Availability is refreshed on each request, and an alternate catalog can be selected with `BUILDCTRL_TOOL_CATALOG`. Extra colon-separated search directories can be supplied through `BUILDCTRL_TOOL_SEARCH_PATH`.

Start a standalone container using the host-side launcher:

```sh
python3 buildctrl/container_setup.py run --crates-root /absolute/path/to/storage --name buildcrate
```

The launcher uses the `buildcrate` image and publishes port 8000 on localhost. Use
`--image buildcrate-slim` to select the slim image; `CRATES_ROOT` can be set
instead of passing `--crates-root`. The storage directory must already exist.
The optional `--name` makes the container easy to identify for VS Code attachment.

### Remote development over SSH

Both images support opt-in, public-key-only SSH directly into the container.
Rebuild the image, then start it on the remote Docker host, providing a readable
file containing the **public** key(s) to authorize:

```sh
python3 buildctrl/container_setup.py run --crates-root /absolute/path/to/storage \
  --image buildcrate-slim --name buildcrate \
  --ssh-authorized-keys /absolute/path/to/authorized_keys \
  --ssh-bind 0.0.0.0 --ssh-port 22 --http-bind 0.0.0.0
```

The host ports must be free. Without the bind options, HTTP listens only on
`127.0.0.1:8000` and SSH, when enabled, on `127.0.0.1:2222`. SSH listens on
port 22 inside the container; publishing host port 22 is optional. This
requires Docker's default permission for a non-root process to bind that port.
The authorized-keys file must be readable by the container's `buildcrate` user
(UID 1000 by default). SSH host keys persist in
`<storage>/.buildcrate-ssh/`; verify the public key's fingerprint through a
trusted channel before accepting it:

```sh
ssh-keygen -lf /absolute/path/to/storage/.buildcrate-ssh/ssh_host_ed25519_key.pub
```

Install **Remote - SSH** and Buildcrate Tools in desktop VS Code. Use
**Remote-SSH: Connect to Host...** to connect as `buildcrate` on the chosen
SSH port, then open `/projects/<project>/src` to edit the mounted source.
For command-line connection, configure an SSH host named `buildcrate` with the
user and published port, then run:

```sh
code --remote ssh-remote+buildcrate /projects/example/src
```

In desktop VS Code settings set `buildcrate.apiUrl` to
`http://<remote-host>:8000`; HTTP connects directly, without an SSH tunnel.
Select the Buildcrate project explicitly if automatic matching does not find it.
**Run (Local)** uses a mounted output or downloads and runs a compatible build on the desktop;
**Run (Remote)** runs it in the container's terminal. SSH sessions are
headless by default. For **Debug (Remote)**, install the Microsoft C/C++
extension in the remote container and build the Debug variant; GDB is included.
Reload VS Code after installing a new version of Buildcrate Tools. Existing
containers must be recreated from the rebuilt image. VS Code's remote server and
extensions in the container's home directory must be reinstalled after a
container is recreated.

**Security:** SSH access grants the `buildcrate` user passwordless sudo inside
the container. The HTTP API and dashboard have no authentication or TLS, and
can execute commands; expose ports only on a trusted, firewalled network or
VPN. Docker port publishing may bypass host firewall rules. Do not mount
private SSH keys into the container.

### Attaching to a local container

To open an existing running container as a VS Code dev environment, use:

```sh
python3 buildctrl/container_setup.py attach buildcrate --workspace-folder /projects
```

The container argument accepts a Docker container name or ID. Add
`--reuse-window` to open it in the active VS Code window. The
`--workspace-folder` argument selects an existing directory inside the container
for VS Code to open (the default is `/projects`). When specified, it also creates
`/workspaces/<directory-name>` as a symlink to that directory. An existing
conflicting path is not replaced. Run this command on the Docker host with the
`code` command and the VS Code Dev Containers extension installed:

```sh
python3 buildctrl/container_setup.py attach buildcrate --workspace-folder /projects/example
```

For Linux desktop graphics, opt in to the host display mounts when **creating**
the standalone container:

```sh
python3 buildctrl/container_setup.py run --crates-root /absolute/path/to/storage --name buildcrate --x11
# Or use --wayland, or both flags.
python3 buildctrl/container_setup.py attach buildcrate --workspace-folder /projects/example --env DISPLAY
```

For container Run and Debug actions to receive Wayland values, attach using:

```sh
python3 buildctrl/container_setup.py attach buildcrate \
  --workspace-folder /projects/example \
  --env XDG_RUNTIME_DIR --env WAYLAND_DISPLAY
```

`--x11` mounts `/tmp/.X11-unix` and, if available, the host's `XAUTHORITY` file
(or `~/.Xauthority`) read-only. It passes `DISPLAY` and the mounted authority
path to the container. `--wayland` mounts the host `XDG_RUNTIME_DIR` at the
same path and passes it and `WAYLAND_DISPLAY`; it requires a live socket.
The container user must have permission to access the display socket and
authorization file, usually requiring matching host/container UIDs. Remote X11
displays and GPU device access may need additional host configuration.

On `attach`, repeat `--env NAME` to copy a host value or `--env NAME=VALUE`
to supply one explicitly. These values override the environment for the
extension's **container** Run and Debug actions; they do not alter existing
processes or other terminals. They are stored in the container at
`/projects/.buildcrate-attach-environment.json` with owner-only permissions and
remain until container removal or a later `attach --clear-env`. Specifying
`--env` replaces the previously exported set. The container's remote VS Code
user must be the same user that runs `docker exec`.

Display forwarding gives container applications access to your desktop. In
particular, mounting the entire Wayland runtime directory exposes its other
sockets and files too, and X11 access can permit observation or control of
other windows. Only enable it for trusted containers. Docker records
container-creation environment variables in its configuration.

The devcontainer initialization similarly uses host `CRATES_ROOT`, or prompts
for a directory when available, and requires Docker Compose. It builds the slim
image from this repository; use **Dev Containers: Rebuild Container** after
updating Buildcrate's application or startup code.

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
image built with the current startup code. For a standalone container, rebuild
the selected image using the commands above and recreate the container. For a
devcontainer, use **Dev Containers: Rebuild Container**. Restarting an existing
container does not update its image. In a devcontainer with this repository
mounted, links can also be restored for the current session:

```sh
cd /workspaces/buildcrate
python3 -c 'from buildctrl.projects import restore_projects; restore_projects()'
```

`GET /api/projects` lists managed projects and their available kits and variants. Kit-to-compiler mappings are stored in `/crates/<project>/kits.json` and recreated from detected defaults when absent. Automatically generated kit names include the detected compiler name and version. `GET /api/projects/<project>/options?kit=<kit>&variant=<variant>` configures the kit and variant and returns available CMake targets. `POST /api/projects/<project>/build` starts a background build with a kit, variant, and target. Build artifacts are stored under `/crates/<project>/build/<kit>/<variant>`, logs under `/crates/<project>/logs`, and build history under `/crates/<project>/history.json`. Poll `GET /api/logs/<job>?offset=<bytes>` for incremental output and completion status.

When a build directory contains `compile_commands.json`, Buildcrate links it from
the project's source directory. Later builds update the symlink; an existing
non-symlink is preserved and the build log reports the conflict. CMake projects
can enable the file with `CMAKE_EXPORT_COMPILE_COMMANDS`.

### Project pipelines

On the project page, use the **New pipeline** (+) icon to add and reorder stages and save,
or select a pipeline and use **Edit pipeline**. The page links to a syntax and
options reference. Stage commands are JSON arrays of strings. Pipeline names
cannot start with a dot or contain a slash. Creating a pipeline cannot overwrite
an existing one.

When a buildable project is selected, the pipeline editor can insert suggestions
generated from the normal build commands for the selected kit, variant, and build
target. For CMake projects these include configure, build-target, and CTest stages.
Inserted suggestions remain editable like any other stage.

Definitions are stored as JSON files in `.crates/pipelines/` in the project
source, linked from `/crates/<project>/pipelines/`. Existing definitions and
kit catalogs in the old `conf` directory are migrated when the project is
accessed. Conflicting destination files are reported and never overwritten.
The source directory must be writable. Changing a project's source switches the
link to the new source's pipeline directory; definitions remain in their
respective source directories.
They can also be edited directly; the filename without `.json` is its name in
the **Pipelines** dropdown. For example, `ci.json`:

```json
{
  "stages": [
    {"name": "Configure", "command": ["cmake", "-S", "${BUILDCRATE_SOURCE_DIR}", "-B", "${BUILDCRATE_BUILD_DIR}", "-DCMAKE_BUILD_TYPE=${BUILDCRATE_VARIANT}", "-DCMAKE_C_COMPILER=${BUILDCRATE_C_COMPILER}"]},
    {"name": "Build", "command": ["cmake", "--build", "${BUILDCRATE_BUILD_DIR}"]},
    {"name": "Test", "command": ["ctest", "--test-dir", "${BUILDCRATE_BUILD_DIR}", "--output-on-failure", "--output-junit", "${BUILDCRATE_RUN_DIR}/tests.xml"], "progress": "ctest", "junit_report": "${BUILDCRATE_RUN_DIR}/tests.xml"}
  ]
}
```

Use **Refresh pipelines and runs** after editing files or to discover runs
started elsewhere, select a pipeline, and use the **Run pipeline** icon.
The compact controls have tooltips and accessible labels; the help icon opens
the pipeline stage syntax reference. The selected run refreshes every two
seconds only while queued or running, then stops after fetching its final
results and stage output. Selecting a run or stage loads it immediately.
If an update fails, use **Refresh pipelines and runs** to retry.
Build history includes completed pipeline runs, including earlier saved runs,
alongside builds. Pipeline test results combine available stage reports. Hover
or focus a graph point to see its run status and, for test points, test status.
Runs without a recorded kit or variant are shown as unspecified.
Connected stage nodes show their status. By default a running stage is
indeterminate. Set a stage's `progress` to `"ctest"` (or select **CTest** in
the editor) to display completed/total tests from normal CTest output. Progress
appears after the first result; unsupported or absent output remains
indeterminate. Optionally set `junit_report` to the same path passed to
`--output-junit`: once the command exits, the node shows the passed, failed and
skipped results using the same JUnit summary as Build. Paths support pipeline
placeholders and relative paths are resolved from the source directory. Use a
run-specific path to avoid stale reports. Missing or invalid reports are shown
as errors but do not alter the stage's exit status.
Click a stage to inspect its
live combined standard output and error; the run
selector also opens previous runs. Stages run sequentially from the project
source directory and stop at the first nonzero exit; remaining stages are
skipped. Commands are argument arrays, not shell strings. Recognized
`${BUILDCRATE_...}` placeholders are replaced within each argument, without
word splitting, before starting the process. The same values are also exported
as environment variables:

| Variable | Value |
| --- | --- |
| `BUILDCRATE_SOURCE_DIR`, `BUILDCRATE_CRATE_DIR`, `BUILDCRATE_OUTPUT_DIR` | Source, crate, and crate `build` directories |
| `BUILDCRATE_PROJECT`, `BUILDCRATE_PIPELINE`, `BUILDCRATE_RUN_ID` | Project and pipeline names and unique run ID |
| `BUILDCRATE_RUN_DIR`, `BUILDCRATE_LOG_DIR` | Run directory and crate logs directory |
| `BUILDCRATE_STAGE_INDEX`, `BUILDCRATE_STAGE_NAME`, `BUILDCRATE_STAGE_LOG` | Zero-based stage index, stage name, and captured log path |
| `BUILDCRATE_KIT`, `BUILDCRATE_VARIANT`, `BUILDCRATE_BUILD_DIR` | Selected kit, variant, and `build/<kit>/<variant>` |
| `BUILDCRATE_C_COMPILER`, `BUILDCRATE_CXX_COMPILER` | Compiler executables configured in the selected kit, if specified |

The Pipeline and Build controls show the same kit and variant selections;
changing either updates both. A run uses the selections at the time it starts.
API clients may
provide both `kit` and `variant` in the run request. Pipelines still run without
these when no build selection is available. Kit, variant, build directory, and
compiler variables are then unavailable, as are compiler variables not defined
by the kit. Referencing an unavailable placeholder fails the stage with an
error. Unknown placeholders are left unchanged. The example requires a kit
with a C compiler and is not a substitute for kit-specific CMake toolchain or
command-prefix settings.

Use a shell explicitly when scripting is needed. Inside shell scripts, prefer
quoted environment references such as `"$BUILDCRATE_BUILD_DIR"` instead of
placeholders: placeholder substitution occurs before the shell parses the
script and does not escape shell metacharacters. The stage log is managed by
Buildcrate; write other reports to separate files, for example in the run
directory. Artifacts and directories are managed by the commands. Output
appears as the command writes it, so some tools may require unbuffered mode.
Only run trusted pipeline files: their commands execute with the Buildcrate
server's permissions.

Runs and stage logs are stored under `/crates/<project>/logs/pipelines/`.
Runs execute in the application process, are not resumed after a restart, and
are reported as interrupted if their owning process is gone. Run the server
with one application worker for pipeline status tracking.
The API lists definitions at `GET /api/projects/<project>/pipelines`, starts
runs with `POST /api/projects/<project>/pipeline-runs` and body
`{"pipeline":"ci","kit":"<kit>","variant":"Debug"}` (kit and variant are
optional together), and lists or retrieves runs at that same path and
`/<run-id>`. Retrieve a definition using `GET /api/projects/<project>/pipelines/<pipeline>`,
create it using `POST` to that path, and update it using `PUT` to that path;
both write methods accept the definition JSON above. Poll
`/<run-id>/stages/<index>/log?offset=<bytes>` for incremental
stage output (indexes start at zero); use `next_offset` for the next request.

`POST /api/projects` requires a name and source directory, for example `{"name":"example","source_directory":"/source/example"}`. It creates `/projects/example` and `/crates/example`, including `conf`, `build`, `logs`, and `history.json`, links `/projects/example/src` to the selected source directory, and links `/projects/example/.crate` to persistent state. It also records the project name and container paths in the `projects` array in `buildcrate_config.json`. If a mount changes and the source link becomes invalid, the dashboard flags the project and allows a replacement source directory to be selected. `PATCH /api/projects/<project>/source` accepts `{"source_directory":"/source/new/path"}` and atomically updates the link. `DELETE /api/projects/<project>` removes the project links, config entry, and persistent state directory, while leaving the external source directory untouched.
