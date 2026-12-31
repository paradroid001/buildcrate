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
container with `container_setup.py run --x11` or `--wayland` and, if needed,
pass variables with `container_setup.py attach --env`. See the repository
[README](../README.md) for examples, permissions, and security considerations.
The attach variables are applied to Buildcrate's container Run and Debug
actions, not to all container processes.

For Local Run, set `buildcrate.localOutputRoot` to the host path
corresponding to the project's output directory (the directory containing kit
directories). If unset, Local Run tries `buildcrate.outputRoot`, then the path
reported by the API. If the executable is not present there, it downloads the
entire selected kit/variant build directory, including its assets, into a
temporary host directory and removes it when the process exits.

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
