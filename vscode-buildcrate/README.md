# Buildcrate Tools for VS Code

This extension connects VS Code to the Buildcrate HTTP API and provides CMake Tools-style controls for projects, kits, variants, build targets, builds, and build outputs.

## Features

- Status-bar project, kit, variant, and target selectors.
- Status-bar actions for **Run (Remote)**, **Run (Local)**, and **Debug (Remote)**.
- Builds submitted through `/api/projects/{name}/build`.
- Live build output streamed into the **Buildcrate** output channel.
- Build output discovery for the selected kit and variant.
- **Buildcrate: Run Build Output in Container** runs the selected output in
  the container's integrated terminal when connected using Dev Containers or
  Remote SSH. Its text output appears in VS Code.
- **Buildcrate: Debug Build Output in Container** uses the container's GDB and
  the Microsoft C/C++ extension, including over Remote SSH. Debug output appears
  in VS Code.
- **Buildcrate: Run Build Output Locally** runs an output on the desktop host,
  using a mounted output directory or downloading the selected build tree.
- **Buildcrate: Debug Build Output Locally** uses a native host debugger.
- Automatic project matching from the Buildcrate `source_target`.

## Development

```bash
npm install
npm run compile
npm test
```

Open this directory in VS Code and press `F5` to launch **Run Buildcrate Tools** in an Extension Development Host.

To produce an installable package with the same Node 22 packaging runtime used for this repository's VSIX:

```bash
npx --yes --package=node@22 --package=@vscode/vsce@4 vsce package
```

Build and install the extension on the desktop host, including when using an
attached container:

```bash
bash .devcontainer/install-buildcrate-extension.sh
```

Run this command from the repository root on the host, then reload the VS Code
window. The extension runs in the UI extension host, so the dev container's
`postCreateCommand` installation does not update a copy already installed on
the desktop. Repeat the host installation after changing the extension.

Both Buildcrate images also compile this VSIX during `docker build`. While a
container is running, download it from the dashboard's **Setup** tab or directly
from:

```text
http://127.0.0.1:8000/dashboard/downloads/buildcrate-tools.vsix
```

Install the download with **Extensions: Install from VSIX...**. The extension
is a UI extension, so install it in desktop VS Code even when the workspace is
connected to a container.

## Configuration

The API URL defaults to `http://127.0.0.1:8000`. It and all selections can be changed in VS Code settings:

- `buildcrate.apiUrl`
- `buildcrate.project`
- `buildcrate.kit`
- `buildcrate.variant`
- `buildcrate.target`
- `buildcrate.outputRoot`
- `buildcrate.localOutputRoot`
- `buildcrate.runArguments`

The remote Run and Debug buttons require VS Code to be attached to the Buildcrate
container, either using Dev Containers or by connecting directly to it with
Remote SSH and opening a folder. They use the output directory reported by the
API, or the container path in `buildcrate.outputRoot`. The executable and source
files must be accessible in that container. Debugging requires GDB and the
Microsoft C/C++ extension installed in the remote container; use a Debug build
for source-level debugging. A headless SSH connection does not provide a
graphical display.

To display a container application's graphical output on the host, start the
container with host display access and then attach VS Code:

```bash
python3 buildctrl/container_setup.py run \
  --crates-root /absolute/path/to/storage --name buildcrate --x11
python3 buildctrl/container_setup.py attach buildcrate \
  --workspace-folder /projects/example --env DISPLAY
```

If the host sets `XAUTHORITY`, include `--env XAUTHORITY` in the attach command.
For Wayland, use:

```bash
python3 buildctrl/container_setup.py run \
  --crates-root /absolute/path/to/storage --name buildcrate --wayland
python3 buildctrl/container_setup.py attach buildcrate \
  --workspace-folder /projects/example \
  --env XDG_RUNTIME_DIR --env WAYLAND_DISPLAY
```

Use both `--x11` and `--wayland` if the application may select either protocol.
See the repository [README](../README.md) for socket permissions and security
considerations. The attach variables are applied to Buildcrate's container Run
and Debug actions, not to all container processes.

To connect through Remote SSH, first enable public-key-only SSH when creating
the container:

```bash
python3 buildctrl/container_setup.py run \
  --crates-root /absolute/path/to/storage --name buildcrate \
  --ssh-authorized-keys /absolute/path/to/authorized_keys
```

By default this publishes container SSH on host port `2222`. Add an entry to the
desktop host's SSH configuration:

```sshconfig
Host buildcrate
    HostName 127.0.0.1
    User buildcrate
    Port 2222
    IdentityFile ~/.ssh/id_ed25519
```

Then open the mounted project with the VS Code Remote - SSH extension:

```bash
code --remote ssh-remote+buildcrate /projects/example/src
```

For a remote Docker host, replace `HostName` with that host and use a port exposed
through the launcher's `--ssh-bind` and `--ssh-port` options. SSH is headless;
it does not automatically forward X11 or Wayland displays.

For Local Run, set `buildcrate.localOutputRoot` to the host path
corresponding to the project's output directory (the directory containing kit
directories). If unset, Local Run tries `buildcrate.outputRoot`, then the path
reported by the API. If the executable is not present there, it downloads the
selected output into a temporary host directory and removes it when the process
exits. Executables inside a package directory transfer only that package and
its resources. An executable directly in the kit/variant directory transfers
the full variant tree so its sibling assets remain available.

Local Run executes the selected file on the desktop host with
`buildcrate.runArguments` and its directory as the working directory. Output
appears in the Buildcrate output channel; interactive standard input is not
available. The user is responsible for host OS, architecture, and any runtime
dependencies not present in the build directory. Only run builds from a trusted
Buildcrate server.

Install the extension locally in VS Code, including when connected to a
container. The API URL must be reachable from the desktop host; set
`buildcrate.apiUrl` to the remote HTTP endpoint when it is directly reachable.
The server must have the output-file download API from this version of
Buildcrate for downloading to work.
