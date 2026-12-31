import * as path from "path";
import { spawn } from "node:child_process";
import { once } from "node:events";
import * as vscode from "vscode";
import { BuildcrateClient } from "./client";
import { parseContainerEnvironment } from "./containerEnvironment";
import { LocalOutput, prepareLocalOutput } from "./localRun";
import { BuildJob, OutputEntry, ProjectBuildOptions, ProjectStatus } from "./models";
import {
  findMatchingProject,
  isExecutableCandidate,
  shellCommand,
  shouldVisitOutputDirectory,
} from "./utils";

const CONFIG_SECTION = "buildcrate";
const LAST_OUTPUT_KEY = "lastOutputPath";
const MAX_OUTPUT_DEPTH = 5;
const MAX_VISITED_DIRECTORIES = 100;
const STATUS_ALIGNMENT = vscode.StatusBarAlignment.Left;

interface Selection {
  project?: ProjectStatus;
  options?: ProjectBuildOptions;
  kit?: string;
  variant?: string;
  target?: string;
}

class BuildcrateTools implements vscode.Disposable {
  private client: BuildcrateClient;
  private readonly output = vscode.window.createOutputChannel("Buildcrate");
  private readonly projectStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 101);
  private readonly kitStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 100);
  private readonly variantStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 99);
  private readonly targetStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 98);
  private readonly buildStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 97);
  private readonly runStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 96);
  private readonly runLocalStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 95);
  private readonly debugStatus = vscode.window.createStatusBarItem(STATUS_ALIGNMENT, 94);
  private readonly state: Selection = {};
  private readonly context: vscode.ExtensionContext;
  private projects: ProjectStatus[] = [];
  private refreshing: Promise<void> | undefined;
  private readonly debugCleanups = new Map<string, () => Promise<void>>();

  public constructor(context: vscode.ExtensionContext) {
    this.context = context;
    this.client = this.createClient();
    this.configureStatusItems();
  }

  public registerCommands(): vscode.Disposable[] {
    return [
      vscode.commands.registerCommand("buildcrate.refresh", () => this.runCommand("Unable to refresh Buildcrate", () => this.refresh(true))),
      vscode.commands.registerCommand("buildcrate.selectProject", () => this.runCommand("Unable to select a project", () => this.selectProject())),
      vscode.commands.registerCommand("buildcrate.selectKit", () => this.runCommand("Unable to select a kit", () => this.selectKit())),
      vscode.commands.registerCommand("buildcrate.selectVariant", () => this.runCommand("Unable to select a variant", () => this.selectVariant())),
      vscode.commands.registerCommand("buildcrate.selectTarget", () => this.runCommand("Unable to select a build target", () => this.selectTarget())),
      vscode.commands.registerCommand("buildcrate.build", () => this.runCommand("Build failed", () => this.build())),
      vscode.commands.registerCommand("buildcrate.run", () => this.runCommand("Unable to run build output in the container", () => this.runOutput())),
      vscode.commands.registerCommand("buildcrate.runLocal", () => this.runCommand("Unable to run build output locally", () => this.runOutputLocally())),
      vscode.commands.registerCommand("buildcrate.debugLocal", () => this.runCommand("Unable to debug build output locally", () => this.debugOutputLocally())),
      vscode.commands.registerCommand("buildcrate.debug", () => this.runCommand("Unable to debug build output in the container", () => this.debugOutputInContainer(this.requireRemoteFolder()))),
      vscode.debug.onDidTerminateDebugSession((session) => {
        const cleanup = this.debugCleanups.get(session.id);
        if (!cleanup) {
          return;
        }
        this.debugCleanups.delete(session.id);
        void cleanup().catch((error: unknown) => this.showFailure("Could not remove downloaded output", error));
      }),
      vscode.workspace.onDidChangeConfiguration((event) => {
        if (event.affectsConfiguration(CONFIG_SECTION)) {
          void this.refresh(true);
        }
      }),
    ];
  }

  public async refresh(showMessage = false): Promise<void> {
    if (this.refreshing) {
      return this.refreshing;
    }

    this.refreshing = this.refreshInternal(showMessage).finally(() => {
      this.refreshing = undefined;
    });
    return this.refreshing;
  }

  public dispose(): void {
    for (const cleanup of this.debugCleanups.values()) {
      void cleanup().catch((error: unknown) => this.showFailure("Could not remove downloaded output", error));
    }
    this.debugCleanups.clear();
    this.output.dispose();
    this.projectStatus.dispose();
    this.kitStatus.dispose();
    this.variantStatus.dispose();
    this.targetStatus.dispose();
    this.buildStatus.dispose();
    this.runStatus.dispose();
    this.runLocalStatus.dispose();
    this.debugStatus.dispose();
  }

  private async refreshInternal(showMessage: boolean): Promise<void> {
    this.client = this.createClient();
    try {
      const snapshot = await this.client.getProjects();
      this.projects = snapshot.projects.filter((project) => project.buildable && project.source_available);
      this.state.project = await this.resolveProject();
      await this.refreshOptions();
      this.updateStatusItems();
      if (showMessage) {
        void vscode.window.setStatusBarMessage(`Buildcrate: refreshed ${this.projects.length} project(s)`, 2500);
      }
    } catch (error) {
      this.projectStatus.text = "$(warning) Buildcrate: disconnected";
      this.projectStatus.tooltip = errorMessage(error);
      this.showFailure("Unable to connect to Buildcrate", error);
    }
  }

  private async selectProject(): Promise<void> {
    await this.refresh();
    const project = await vscode.window.showQuickPick(
      this.projects.map((item) => ({
        label: item.name,
        description: item.build_system ?? undefined,
        detail: item.source_target ?? item.source_directory,
        project: item,
        picked: item.name === this.state.project?.name,
      })),
      { placeHolder: "Select a Buildcrate project" },
    );
    if (!project) {
      return;
    }
    await this.setConfiguration("project", project.project.name);
    this.state.project = project.project;
    await this.refreshOptions();
    this.updateStatusItems();
  }

  private async selectKit(): Promise<void> {
    await this.requireProject();
    const kit = await this.pickOption("kit", this.state.options?.kits ?? []);
    if (kit) {
      this.state.kit = kit;
      await this.setConfiguration("kit", kit);
      await this.refreshOptions();
      this.updateStatusItems();
    }
  }

  private async selectVariant(): Promise<void> {
    await this.requireProject();
    const variant = await this.pickOption("variant", this.state.options?.variants ?? []);
    if (variant) {
      this.state.variant = variant;
      await this.setConfiguration("variant", variant);
      await this.refreshOptions();
      this.updateStatusItems();
    }
  }

  private async selectTarget(): Promise<void> {
    await this.requireProject();
    const target = await this.pickOption("build target", this.state.options?.targets ?? []);
    if (target) {
      this.state.target = target;
      await this.setConfiguration("target", target);
      this.updateStatusItems();
    }
  }

  private async build(): Promise<void> {
    await this.requireSelections();
    const project = this.state.project;
    const kit = this.state.kit;
    const variant = this.state.variant;
    const target = this.state.target;
    if (!project || !kit || !variant || !target) {
      return;
    }

    this.output.clear();
    this.output.show(true);
    this.output.appendLine(`Buildcrate: ${project.name} (${kit}, ${variant}, target ${target})`);
    const job = await this.client.createBuild(project.name, {
      kit,
      variant,
      target,
      run_tests: false,
    });
    await vscode.window.withProgress(
      {
        location: vscode.ProgressLocation.Notification,
        title: `Buildcrate: building ${target}`,
        cancellable: false,
      },
      async () => this.streamBuild(job),
    );
  }

  private async streamBuild(job: BuildJob): Promise<void> {
    const interval = this.configuration().get<number>("pollIntervalMs", 500);
    let offset = 0;
    while (true) {
      const log = await this.client.getBuildLog(job.id, offset);
      if (log.log) {
        this.output.append(log.log);
      }
      offset = log.next_offset;
      if (log.finished) {
        this.output.appendLine("");
        if (log.status === "succeeded") {
          void vscode.window.showInformationMessage(`Buildcrate: ${job.target} built successfully.`);
        } else {
          const action = await vscode.window.showErrorMessage(
            `Buildcrate: ${job.target} failed${log.return_code === null ? "" : ` (exit ${log.return_code})`}.`,
            "Show Logs",
          );
          if (action === "Show Logs") {
            this.output.show();
          }
        }
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, interval));
    }
  }

  private async runOutput(): Promise<void> {
    const remoteFolder = this.requireRemoteFolder();
    await this.requireSelections();
    const project = this.state.project;
    const kit = this.state.kit;
    const variant = this.state.variant;
    if (!project || !kit || !variant) {
      return;
    }

    const candidates = await vscode.window.withProgress(
      {
        location: vscode.ProgressLocation.Notification,
        title: "Buildcrate: finding build outputs",
      },
      () => this.findOutputs(project.name, `${kit}/${variant}`),
    );
    if (candidates.length === 0) {
      throw new Error(`No executable output found for ${kit}/${variant}. Build a target first.`);
    }

    const selected = await this.pickOutput(candidates);
    if (!selected) {
      return;
    }

    await this.context.workspaceState.update(`${LAST_OUTPUT_KEY}:${kit}:${variant}`, selected.path);
    const outputRoot = this.configuration().get<string>("outputRoot", "").trim() || project.output_directory;
    const executable = path.posix.resolve(outputRoot, ...selected.path.split("/"));
    try {
      const info = await vscode.workspace.fs.stat(remoteFolder.uri.with({ path: executable }));
      if (!(info.type & vscode.FileType.File)) {
        throw new Error("Output is not a file.");
      }
    } catch {
      throw new Error(
        `The selected output is not accessible in the container at ${executable}. ` +
        "Set buildcrate.outputRoot to the container's project output directory if necessary.",
      );
    }
    const arguments_ = this.configuration().get<string[]>("runArguments", []);
    const environment = await this.containerEnvironment(remoteFolder);
    const terminal = vscode.window.createTerminal({
      name: `Buildcrate: ${selected.name}`,
      cwd: remoteFolder.uri.with({ path: path.posix.dirname(executable) }),
      env: environment,
    });
    terminal.show();
    terminal.sendText(shellCommand(executable, path.posix.dirname(executable), arguments_, "linux"), true);
  }

  private async runOutputLocally(): Promise<void> {
    const { selected, local } = await this.prepareLocalOutput();
    const args = this.configuration().get<string[]>("runArguments", []);
    this.output.show(true);
    this.output.appendLine(`Running locally: ${selected.name}`);
    const child = spawn(local.executable, args, {
      cwd: path.dirname(local.executable),
      stdio: ["ignore", "pipe", "pipe"],
    });
    child.stdout.on("data", (chunk: Buffer) => this.output.append(chunk.toString()));
    child.stderr.on("data", (chunk: Buffer) => this.output.append(chunk.toString()));
    try {
      await once(child, "spawn");
    } catch (error) {
      await local.cleanup();
      throw error;
    }
    child.once("close", (code, signal) => {
      this.output.appendLine(`Local process exited ${signal ? `on ${signal}` : `with code ${code}`}.`);
      void local.cleanup().catch((error: unknown) => this.showFailure("Could not remove downloaded output", error));
    });
  }

  private async debugOutputLocally(): Promise<void> {
    const { selected, local } = await this.prepareLocalOutput();
    const args = this.configuration().get<string[]>("runArguments", []);
    const debugConfiguration: vscode.DebugConfiguration = process.platform === "win32"
      ? {
          name: `Buildcrate: ${selected.name}`,
          type: "cppvsdbg",
          request: "launch",
          program: local.executable,
          cwd: path.dirname(local.executable),
          args,
          stopAtEntry: false,
        }
      : {
          name: `Buildcrate: ${selected.name}`,
          type: "cppdbg",
          request: "launch",
          program: local.executable,
          cwd: path.dirname(local.executable),
          args,
          stopAtEntry: false,
          MIMode: process.platform === "darwin" ? "lldb" : "gdb",
        };
    const started = await vscode.debug.startDebugging(undefined, debugConfiguration);
    if (!started) {
      await local.cleanup();
      throw new Error("The local debugger could not be started.");
    }
    const session = vscode.debug.activeDebugSession;
    if (session) {
      this.debugCleanups.set(session.id, local.cleanup);
    } else {
      await local.cleanup();
      throw new Error("The local debugger session was not available.");
    }
  }

  private async debugOutputInContainer(remoteFolder: vscode.WorkspaceFolder): Promise<void> {
    await this.requireSelections();
    const project = this.state.project;
    const kit = this.state.kit;
    const variant = this.state.variant;
    if (!project || !kit || !variant) {
      return;
    }

    const candidates = await vscode.window.withProgress({
      location: vscode.ProgressLocation.Notification,
      title: "Buildcrate: finding build outputs",
    }, () => this.findOutputs(project.name, `${kit}/${variant}`));
    if (!candidates.length) {
      throw new Error(`No executable output found for ${kit}/${variant}. Build a target first.`);
    }
    const selected = await this.pickOutput(candidates);
    if (!selected) {
      return;
    }
    await this.context.workspaceState.update(`${LAST_OUTPUT_KEY}:${kit}:${variant}`, selected.path);

    const outputRoot = this.configuration().get<string>("outputRoot", "").trim() || project.output_directory;
    const executable = path.posix.resolve(outputRoot, ...selected.path.split("/"));
    const info = await vscode.workspace.fs.stat(remoteFolder.uri.with({ path: executable }));
    if (!(info.type & vscode.FileType.File)) {
      throw new Error("Output is not a file.");
    }

    const args = this.configuration().get<string[]>("runArguments", []);
    const environment = await this.containerEnvironment(remoteFolder);
    const debugConfiguration: vscode.DebugConfiguration = {
      name: `Buildcrate: ${selected.name}`,
      type: "cppdbg",
      request: "launch",
      program: executable,
      cwd: path.posix.dirname(executable),
      args,
      stopAtEntry: false,
      MIMode: "gdb",
      externalConsole: false,
      environment: Object.entries(environment).map(([name, value]) => ({ name, value })),
    };
    const started = await vscode.debug.startDebugging(remoteFolder, debugConfiguration);
    if (!started) {
      throw new Error("The debugger could not be started in the container.");
    }
  }

  private requireRemoteFolder(): vscode.WorkspaceFolder {
    const remoteFolder = vscode.workspace.workspaceFolders?.find((folder) => folder.uri.scheme === "vscode-remote");
    if (!remoteFolder || !["dev-container", "attached-container", "ssh-remote"].includes(vscode.env.remoteName ?? "")) {
      throw new Error("Connect VS Code to the Buildcrate container using Dev Containers or Remote SSH before running or debugging in it.");
    }
    return remoteFolder;
  }

  private async containerEnvironment(folder: vscode.WorkspaceFolder): Promise<Record<string, string>> {
    const uri = folder.uri.with({ path: "/projects/.buildcrate-attach-environment.json" });
    let data: Uint8Array;
    try {
      data = await vscode.workspace.fs.readFile(uri);
    } catch (error) {
      if (error instanceof vscode.FileSystemError && error.code === "FileNotFound") {
        return {};
      }
      throw error;
    }
    return parseContainerEnvironment(Buffer.from(data).toString("utf8"));
  }

  private async prepareLocalOutput(): Promise<{ selected: OutputEntry; local: LocalOutput }> {
    await this.requireSelections();
    const { project, kit, variant } = this.state;
    if (!project || !kit || !variant) {
      throw new Error("Select a project, kit, and variant first.");
    }
    const candidates = await this.findOutputs(project.name, `${kit}/${variant}`);
    if (!candidates.length) {
      throw new Error(`No executable output found for ${kit}/${variant}. Build a target first.`);
    }
    const selected = await this.pickOutput(candidates);
    if (!selected) {
      throw new Error("No build output was selected.");
    }
    await this.context.workspaceState.update(`${LAST_OUTPUT_KEY}:${kit}:${variant}`, selected.path);
    const root = this.configuration().get<string>("localOutputRoot", "").trim()
      || this.configuration().get<string>("outputRoot", "").trim()
      || project.output_directory;
    const local = await vscode.window.withProgress({
      location: vscode.ProgressLocation.Notification,
      title: "Buildcrate: preparing local output",
    }, () => prepareLocalOutput(this.client, project.name, kit, variant, selected.path, root));
    return { selected, local };
  }

  private async findOutputs(project: string, rootPath: string): Promise<OutputEntry[]> {
    const candidates: OutputEntry[] = [];
    const queue: Array<{ path: string; depth: number }> = [{ path: rootPath, depth: 0 }];
    let visitedDirectories = 0;

    while (queue.length > 0 && visitedDirectories < MAX_VISITED_DIRECTORIES) {
      const current = queue.shift();
      if (!current) {
        break;
      }
      visitedDirectories += 1;
      const listing = await this.client.getOutputs(project, current.path);
      for (const entry of listing.entries) {
        if (isExecutableCandidate(entry)) {
          candidates.push(entry);
        } else if (current.depth < MAX_OUTPUT_DEPTH && shouldVisitOutputDirectory(entry)) {
          queue.push({ path: entry.path, depth: current.depth + 1 });
        }
      }
    }

    return candidates;
  }

  private async pickOutput(candidates: OutputEntry[]): Promise<OutputEntry | undefined> {
    const key = `${LAST_OUTPUT_KEY}:${this.state.kit}:${this.state.variant}`;
    const lastPath = this.context.workspaceState.get<string>(key);
    const preferredName = this.state.target === "all" ? undefined : this.state.target;
    const items = candidates
      .sort((left, right) => {
        const leftPriority = Number(left.path === lastPath) * 10 + Number(left.name === preferredName);
        const rightPriority = Number(right.path === lastPath) * 10 + Number(right.name === preferredName);
        return rightPriority - leftPriority || left.path.localeCompare(right.path);
      })
      .map((entry) => ({
        label: entry.name,
        description: entry.path,
        entry,
        picked: entry.path === lastPath,
      }));

    if (items.length === 1 || items[0].entry.name === preferredName) {
      return items[0].entry;
    }
    return (await vscode.window.showQuickPick(items, {
      placeHolder: "Select a build output to run",
      matchOnDescription: true,
    }))?.entry;
  }

  private async resolveProject(): Promise<ProjectStatus | undefined> {
    const configuredName = this.configuration().get<string>("project", "").trim();
    if (configuredName) {
      const configured = this.projects.find((project) => project.name === configuredName);
      if (configured) {
        return configured;
      }
      this.output.appendLine(`Configured Buildcrate project "${configuredName}" was not found.`);
    }

    const workspacePaths = vscode.workspace.workspaceFolders?.map((folder) => folder.uri.fsPath) ?? [];
    const matched = findMatchingProject(this.projects, workspacePaths);
    if (matched) {
      return matched;
    }
    return this.projects.length === 1 ? this.projects[0] : undefined;
  }

  private async refreshOptions(): Promise<void> {
    if (!this.state.project) {
      this.state.options = undefined;
      this.state.kit = undefined;
      this.state.variant = undefined;
      this.state.target = undefined;
      return;
    }

    const configured = this.configuration();
    const configuredKit = configured.get<string>("kit", "");
    const configuredVariant = configured.get<string>("variant", "");
    const configuredTarget = configured.get<string>("target", "all");
    const options = await this.client.getOptions(
      this.state.project.name,
      configuredKit || undefined,
      configuredVariant || undefined,
    );
    if (options.error) {
      throw new Error(options.error);
    }

    this.state.options = options;
    this.state.kit = options.kits.includes(configuredKit)
      ? configuredKit
      : options.selected_kit || options.kits[0];
    this.state.variant = options.variants.includes(configuredVariant)
      ? configuredVariant
      : options.selected_variant || options.variants[0];
    this.state.target = options.targets.includes(configuredTarget) ? configuredTarget : "all";
  }

  private async requireProject(): Promise<void> {
    if (!this.state.project) {
      await this.selectProject();
    }
    if (!this.state.project) {
      throw new Error("Select a Buildcrate project first.");
    }
  }

  private async requireSelections(): Promise<void> {
    await this.requireProject();
    if (!this.state.kit) {
      await this.selectKit();
    }
    if (!this.state.variant) {
      await this.selectVariant();
    }
    if (!this.state.target) {
      await this.selectTarget();
    }
    if (!this.state.kit || !this.state.variant || !this.state.target) {
      throw new Error("Select a kit, variant, and build target first.");
    }
  }

  private async pickOption(kind: string, values: string[]): Promise<string | undefined> {
    if (values.length === 0) {
      throw new Error(`Buildcrate did not report any available ${kind}s.`);
    }
    if (values.length === 1) {
      return values[0];
    }
    return vscode.window.showQuickPick(values, { placeHolder: `Select a Buildcrate ${kind}` });
  }

  private async runCommand(title: string, command: () => Promise<unknown>): Promise<void> {
    try {
      await command();
    } catch (error) {
      this.showFailure(title, error);
    }
  }

  private configureStatusItems(): void {
    this.projectStatus.command = "buildcrate.selectProject";
    this.kitStatus.command = "buildcrate.selectKit";
    this.variantStatus.command = "buildcrate.selectVariant";
    this.targetStatus.command = "buildcrate.selectTarget";
    this.buildStatus.command = "buildcrate.build";
    this.runStatus.command = "buildcrate.run";
    this.runLocalStatus.command = "buildcrate.runLocal";
    this.debugStatus.command = "buildcrate.debug";
    this.buildStatus.text = "$(tools) Build";
    this.runStatus.text = "$(play) Run (Remote)";
    this.runLocalStatus.text = "$(play) Run (Local)";
    this.debugStatus.text = "$(debug-alt) Debug (Remote)";
    for (const item of [
      this.projectStatus,
      this.kitStatus,
      this.variantStatus,
      this.targetStatus,
      this.buildStatus,
      this.runStatus,
      this.runLocalStatus,
      this.debugStatus,
    ]) {
      item.show();
    }
    this.updateStatusItems();
  }

  private updateStatusItems(): void {
    this.projectStatus.text = `$(folder) ${this.state.project?.name ?? "Select project"}`;
    this.kitStatus.text = `$(tools) ${this.state.kit ?? "Select kit"}`;
    this.variantStatus.text = `$(symbol-color) ${this.state.variant ?? "Select variant"}`;
    this.targetStatus.text = `$(target) ${this.state.target ?? "Select target"}`;
    this.projectStatus.tooltip = "Select Buildcrate project";
    this.kitStatus.tooltip = "Select Buildcrate kit";
    this.variantStatus.tooltip = "Select Buildcrate variant";
    this.targetStatus.tooltip = "Select Buildcrate build target";
    this.buildStatus.tooltip = "Build the selected target with Buildcrate";
    this.runStatus.tooltip = "Run a built output in the Buildcrate container";
    this.runLocalStatus.tooltip = "Run a built output on the local host";
    this.debugStatus.tooltip = "Debug a built output in the container";
  }

  private configuration(): vscode.WorkspaceConfiguration {
    return vscode.workspace.getConfiguration(CONFIG_SECTION);
  }

  private createClient(): BuildcrateClient {
    return new BuildcrateClient(this.configuration().get<string>("apiUrl", "http://127.0.0.1:8000"));
  }

  private async setConfiguration(key: string, value: string): Promise<void> {
    await this.configuration().update(key, value, vscode.ConfigurationTarget.Workspace);
  }

  private showFailure(title: string, error: unknown): void {
    const message = errorMessage(error);
    this.output.appendLine(`${title}: ${message}`);
    void vscode.window.showErrorMessage(`${title}: ${message}`, "Show Logs").then((action) => {
      if (action === "Show Logs") {
        this.output.show();
      }
    });
  }
}

export function activate(context: vscode.ExtensionContext): void {
  const tools = new BuildcrateTools(context);
  context.subscriptions.push(tools, ...tools.registerCommands());
  void tools.refresh();
}

export function deactivate(): void {
  // VS Code disposes extension subscriptions automatically.
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
