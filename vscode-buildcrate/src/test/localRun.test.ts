import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { access, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import test from "node:test";
import { AddressInfo } from "node:net";
import { BuildcrateClient } from "../client";
import { prepareLocalOutput } from "../localRun";

test("uses a mounted executable without downloading it", { skip: process.platform === "win32" }, async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "buildcrate-test-"));
  try {
    const directory = path.join(root, "linux", "Debug");
    await mkdir(directory, { recursive: true });
    const executable = path.join(directory, "game");
    await writeFile(executable, "#!/bin/sh\ncat asset.txt\n", { mode: 0o755 });
    await writeFile(path.join(directory, "asset.txt"), "mounted");
    const result = await prepareLocalOutput(
      new BuildcrateClient("http://127.0.0.1:1"), "game", "linux", "Debug",
      "linux/Debug/game", root,
    );
    assert.equal(result.executable, executable);
    const run = spawnSync(result.executable, { cwd: directory, encoding: "utf8" });
    assert.equal(run.status, 0, run.stderr);
    assert.equal(run.stdout, "mounted");
    await result.cleanup();
    assert.equal(await readFile(path.join(directory, "asset.txt"), "utf8"), "mounted");
  } finally {
    await rm(root, { recursive: true });
  }
});

test("downloads the selected build tree and runs with its assets", { skip: process.platform === "win32" }, async () => {
  const script = "#!/bin/sh\nprintf '%s:' \"$1\"\ncat assets/data.txt\n";
  const server = createServer((request, response) => {
    const url = new URL(request.url ?? "/", "http://localhost");
    const output = url.searchParams.get("path");
    if (url.pathname.endsWith("/outputs")) {
      const entries = output === "linux/Debug" ? [
        { name: "game", path: "linux/Debug/game", directory: false, size: script.length },
        { name: "assets", path: "linux/Debug/assets", directory: true, size: null },
      ] : [
        { name: "data.txt", path: "linux/Debug/assets/data.txt", directory: false, size: 5 },
      ];
      response.setHeader("content-type", "application/json");
      response.end(JSON.stringify({ project: "game", path: output, entries }));
    } else if (url.pathname.endsWith("/outputs/file")) {
      response.setHeader("x-buildcrate-mode", String(output?.endsWith("/game") ? 0o755 : 0o644));
      response.end(output?.endsWith("/game") ? script : "asset");
    } else {
      response.writeHead(404).end();
    }
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const root = await mkdtemp(path.join(os.tmpdir(), "buildcrate-test-"));
  try {
    const client = new BuildcrateClient(`http://127.0.0.1:${(server.address() as AddressInfo).port}`);
    const result = await prepareLocalOutput(client, "game", "linux", "Debug", "linux/Debug/game", root);
    const run = spawnSync(result.executable, ["hello"], {
      cwd: path.dirname(result.executable), encoding: "utf8",
    });
    assert.equal(run.status, 0, run.stderr);
    assert.equal(run.stdout, "hello:asset");
    await result.cleanup();
    await assert.rejects(access(result.executable));
  } finally {
    await rm(root, { recursive: true });
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

test("downloads only the package containing the selected executable", { skip: process.platform === "win32" }, async () => {
  const requestedListings: string[] = [];
  const requestedFiles: string[] = [];
  const script = "#!/bin/sh\ncat resources/data.txt\n";
  const server = createServer((request, response) => {
    const url = new URL(request.url ?? "/", "http://localhost");
    const output = url.searchParams.get("path") ?? "";
    if (url.pathname.endsWith("/outputs")) {
      requestedListings.push(output);
      const entries = output === "linux/Debug/GamePackage" ? [
        { name: "game", path: "linux/Debug/GamePackage/game", directory: false, size: script.length },
        { name: "resources", path: "linux/Debug/GamePackage/resources", directory: true, size: null },
      ] : output === "linux/Debug/GamePackage/resources" ? [
        { name: "data.txt", path: "linux/Debug/GamePackage/resources/data.txt", directory: false, size: 7 },
      ] : [];
      response.setHeader("content-type", "application/json");
      response.end(JSON.stringify({ project: "game", path: output, entries }));
    } else if (url.pathname.endsWith("/outputs/file")) {
      requestedFiles.push(output);
      response.setHeader("x-buildcrate-mode", String(output.endsWith("/game") ? 0o755 : 0o644));
      response.end(output.endsWith("/game") ? script : "package");
    } else {
      response.writeHead(404).end();
    }
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const root = await mkdtemp(path.join(os.tmpdir(), "buildcrate-test-"));
  try {
    const client = new BuildcrateClient(`http://127.0.0.1:${(server.address() as AddressInfo).port}`);
    const result = await prepareLocalOutput(
      client, "game", "linux", "Debug", "linux/Debug/GamePackage/game", root,
    );
    const run = spawnSync(result.executable, {
      cwd: path.dirname(result.executable), encoding: "utf8",
    });
    assert.equal(run.status, 0, run.stderr);
    assert.equal(run.stdout, "package");
    assert.deepEqual(requestedListings, [
      "linux/Debug/GamePackage",
      "linux/Debug/GamePackage/resources",
    ]);
    assert.deepEqual(requestedFiles, [
      "linux/Debug/GamePackage/game",
      "linux/Debug/GamePackage/resources/data.txt",
    ]);
    await result.cleanup();
  } finally {
    await rm(root, { recursive: true });
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

test("rejects output paths outside the chosen build", async () => {
  const client = new BuildcrateClient("http://127.0.0.1:1");
  await assert.rejects(
    prepareLocalOutput(client, "game", "linux", "Debug", "linux/Debug/../../outside", "/tmp"),
    /Invalid output path/,
  );
});

test("rejects unexpected output entries from the server", async () => {
  const server = createServer((_request, response) => {
    response.setHeader("content-type", "application/json");
    response.end(JSON.stringify({
      project: "game",
      path: "linux/Debug",
      entries: [{ name: "escape", path: "linux/Debug/../escape", directory: false, size: 1 }],
    }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const root = await mkdtemp(path.join(os.tmpdir(), "buildcrate-test-"));
  try {
    const client = new BuildcrateClient(`http://127.0.0.1:${(server.address() as AddressInfo).port}`);
    await assert.rejects(
      prepareLocalOutput(client, "game", "linux", "Debug", "linux/Debug/game", root),
      /Unexpected output path/,
    );
  } finally {
    await rm(root, { recursive: true });
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});
