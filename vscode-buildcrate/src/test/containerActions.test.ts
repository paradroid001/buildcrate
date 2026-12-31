import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import Module from "node:module";
import * as path from "node:path";
import test from "node:test";
import type * as vscode from "vscode";

test("container and local actions appear in the editor toolbar with icons", () => {
  const manifest = JSON.parse(readFileSync(path.join(__dirname, "../../package.json"), "utf8")) as {
    contributes: {
      commands: Array<{ command: string; icon?: string }>;
      menus: { "editor/title": Array<{ command: string }> };
    };
  };
  for (const command of ["buildcrate.run", "buildcrate.runLocal", "buildcrate.debug"]) {
    assert.ok(manifest.contributes.commands.find((entry) => entry.command === command)?.icon);
    assert.ok(manifest.contributes.menus["editor/title"].some((entry) => entry.command === command));
  }
});

test("container and SSH Run and Debug use remote artifacts and optional attach environment", async (t) => {
  const commands = new Map<string, () => Promise<void>>();
  const uri = {
    scheme: "vscode-remote",
    fsPath: "/projects/example",
    with: ({ path }: { path: string }) => ({ path }),
  };
  const folder = { uri };
  const environment = { DISPLAY: ":8", WAYLAND_DISPLAY: "wayland-0" };
  let terminalOptions: { cwd: { path: string }; env: Record<string, string> } | undefined;
  let terminalCommand = "";
  let debugFolder: unknown;
  let debugConfiguration: vscode.DebugConfiguration | undefined;
  const errors: string[] = [];
  const disposable = { dispose() {} };
  const statusItems: Array<{
    command?: string;
    text?: string;
    shown: boolean;
    disposed: boolean;
    show(): void;
    dispose(): void;
  }> = [];
  const vscodeMock = {
    StatusBarAlignment: { Left: 1 },
    ProgressLocation: { Notification: 1 },
    FileType: { File: 1 },
    FileSystemError: class FileSystemError extends Error { code = ""; },
    env: { remoteName: "attached-container" as string | undefined },
    commands: {
      registerCommand(name: string, callback: () => Promise<void>) {
        commands.set(name, callback);
        return disposable;
      },
    },
    window: {
      createOutputChannel: () => ({ ...disposable, append() {}, appendLine() {}, show() {} }),
      createStatusBarItem: () => {
        const item = {
          shown: false,
          disposed: false,
          show() { this.shown = true; },
          dispose() { this.disposed = true; },
        };
        statusItems.push(item);
        return item;
      },
      withProgress: (_options: unknown, callback: () => Promise<unknown>) => callback(),
      createTerminal: (options: typeof terminalOptions) => {
        terminalOptions = options;
        return { show() {}, sendText: (command: string) => { terminalCommand = command; } };
      },
      setStatusBarMessage() {},
      showErrorMessage: async (message: string) => { errors.push(message); return undefined; },
    },
    workspace: {
      workspaceFolders: [folder],
      getConfiguration: () => ({
        get: (name: string, defaultValue: unknown) => name === "runArguments" ? ["hello world"] : defaultValue,
      }),
      onDidChangeConfiguration: () => disposable,
      fs: {
        stat: async (file: { path: string }) => {
          assert.equal(file.path, "/crates/example/build/kit/Debug/game");
          return { type: 1 };
        },
        readFile: async (file: { path: string }) => {
          assert.equal(file.path, "/projects/.buildcrate-attach-environment.json");
          if (vscodeMock.env.remoteName === "ssh-remote") {
            const error = new vscodeMock.FileSystemError();
            error.code = "FileNotFound";
            throw error;
          }
          return Buffer.from(JSON.stringify(environment));
        },
      },
    },
    debug: {
      onDidTerminateDebugSession: () => disposable,
      startDebugging: async (selectedFolder: unknown, config: vscode.DebugConfiguration) => {
        debugFolder = selectedFolder;
        debugConfiguration = config;
        return true;
      },
    },
  };
  const originalRequire = Module.prototype.require;
  Module.prototype.require = function (id: string) {
    return id === "vscode" ? vscodeMock : originalRequire.call(this, id);
  };
  let activate: typeof import("../extension").activate;
  try {
    ({ activate } = require("../extension") as typeof import("../extension"));
  } finally {
    Module.prototype.require = originalRequire;
  }
  t.mock.method(globalThis, "fetch", async (input: string | URL | Request) => {
    const url = new URL(input.toString());
    const result = url.pathname.endsWith("/options")
      ? { kits: ["kit"], variants: ["Debug"], targets: ["all"], selected_kit: "kit", selected_variant: "Debug", error: null }
      : url.pathname.endsWith("/outputs")
        ? { project: "example", path: "kit/Debug", entries: [{ name: "game", path: "kit/Debug/game", directory: false, size: 1 }] }
        : { projects: [{
          name: "example", buildable: true, source_available: true, source_directory: "/projects/example/src",
          source_target: "/projects/example", output_directory: "/crates/example/build",
        }] };
    return new Response(JSON.stringify(result), { status: 200 });
  });
  const subscriptions: Array<{ dispose(): void }> = [];
  const context = {
    subscriptions,
    workspaceState: { get: () => undefined, update: async () => {} },
  };
  Reflect.apply(activate, undefined, [context]);
  for (const [command, label] of [
    ["buildcrate.run", "$(play) Run (Remote)"],
    ["buildcrate.runLocal", "$(play) Run (Local)"],
    ["buildcrate.debug", "$(debug-alt) Debug (Remote)"],
  ]) {
    const item = statusItems.find((status) => status.command === command);
    assert.ok(item?.shown, `${command} is visible`);
    assert.equal(item.text, label);
    assert.ok(commands.has(command), `${command} is registered`);
  }
  await commands.get("buildcrate.refresh")?.();
  await commands.get("buildcrate.run")?.();
  assert.equal(terminalOptions?.cwd.path, "/crates/example/build/kit/Debug");
  assert.deepEqual(terminalOptions?.env, environment);
  assert.match(terminalCommand, /'\/crates\/example\/build\/kit\/Debug\/game' 'hello world'/);

  await commands.get("buildcrate.debug")?.();
  assert.equal(debugFolder, folder);
  assert.equal(debugConfiguration?.program, "/crates/example/build/kit/Debug/game");
  assert.equal(debugConfiguration?.cwd, "/crates/example/build/kit/Debug");
  assert.deepEqual(debugConfiguration?.args, ["hello world"]);
  assert.deepEqual(debugConfiguration?.environment, [
    { name: "DISPLAY", value: ":8" }, { name: "WAYLAND_DISPLAY", value: "wayland-0" },
  ]);

  vscodeMock.env.remoteName = "ssh-remote";
  await commands.get("buildcrate.run")?.();
  assert.equal(terminalOptions?.cwd.path, "/crates/example/build/kit/Debug");
  assert.deepEqual(terminalOptions?.env, {});
  assert.match(terminalCommand, /'\/crates\/example\/build\/kit\/Debug\/game' 'hello world'/);

  await commands.get("buildcrate.debug")?.();
  assert.equal(debugFolder, folder);
  assert.equal(debugConfiguration?.program, "/crates/example/build/kit/Debug/game");
  assert.equal(debugConfiguration?.MIMode, "gdb");
  assert.deepEqual(debugConfiguration?.environment, []);
  assert.deepEqual(errors, []);

  vscodeMock.env.remoteName = undefined;
  await commands.get("buildcrate.run")?.();
  assert.match(errors[0], /Remote SSH/);
  subscriptions[0].dispose();
  for (const command of ["buildcrate.run", "buildcrate.runLocal", "buildcrate.debug"]) {
    assert.equal(statusItems.find((status) => status.command === command)?.disposed, true);
  }
});
