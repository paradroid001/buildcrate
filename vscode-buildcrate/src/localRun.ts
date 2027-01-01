import { constants } from "node:fs";
import { access, chmod, mkdir, mkdtemp, open, rm, stat } from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { BuildcrateClient } from "./client";

export interface LocalOutput {
  executable: string;
  cleanup(): Promise<void>;
}

function checkedPath(root: string, relative: string): string {
  const parts = relative.split("/");
  if (parts.some((part) => !part || part === "." || part === ".." || part.includes("\\") || part.includes("\0"))) {
    throw new Error(`Invalid output path: ${relative}`);
  }
  const result = path.resolve(root, ...parts);
  const localRelative = path.relative(root, result);
  if (!localRelative || localRelative === ".." || localRelative.startsWith(`..${path.sep}`) || path.isAbsolute(localRelative)) {
    throw new Error(`Output path escapes the download directory: ${relative}`);
  }
  return result;
}

export async function prepareLocalOutput(
  client: BuildcrateClient, project: string, kit: string, variant: string,
  selectedPath: string, outputRoot: string,
): Promise<LocalOutput> {
  const selection = `${kit}/${variant}`;
  if (!selectedPath.startsWith(`${selection}/`)) {
    throw new Error("Selected output is outside the chosen kit and variant.");
  }
  const localFile = checkedPath(path.resolve(outputRoot), selectedPath);
  try {
    const info = await stat(localFile);
    if (!info.isFile()) {
      throw new Error(`Local output is not a file: ${localFile}`);
    }
    await access(localFile, constants.X_OK);
    return { executable: localFile, cleanup: async () => {} };
  } catch (error) {
    if (!(error instanceof Error && "code" in error && error.code === "ENOENT")) {
      throw error;
    }
  }

  const temporary = await mkdtemp(path.join(os.tmpdir(), "buildcrate-local-"));
  try {
    const selectedRelativeParts = selectedPath.slice(selection.length + 1).split("/");
    const downloadRoot = selectedRelativeParts.length > 1
      ? `${selection}/${selectedRelativeParts[0]}`
      : selection;
    const queue = [downloadRoot];
    while (queue.length) {
      const current = queue.shift();
      if (!current) {
        break;
      }
      const listing = await client.getOutputs(project, current);
      for (const entry of listing.entries) {
        if (path.posix.dirname(entry.path) !== current || path.posix.basename(entry.path) !== entry.name) {
          throw new Error(`Unexpected output path returned by Buildcrate: ${entry.path}`);
        }
        const destination = checkedPath(temporary, entry.path);
        if (entry.directory) {
          await mkdir(destination, { recursive: true });
          queue.push(entry.path);
          continue;
        }
        await mkdir(path.dirname(destination), { recursive: true });
        const response = await client.getOutputFile(project, entry.path);
        const modeHeader = response.headers.get("x-buildcrate-mode");
        const mode = Number(modeHeader);
        if (!response.body || modeHeader === null || !/^\d+$/.test(modeHeader) || !Number.isInteger(mode) || mode < 0 || mode > 0o777) {
          throw new Error(`Invalid download response for ${entry.path}`);
        }
        const file = await open(destination, "wx", 0o600);
        try {
          const reader = response.body.getReader();
          try {
            while (true) {
              const { done, value } = await reader.read();
              if (done) {
                break;
              }
              await file.writeFile(value);
            }
          } finally {
            reader.releaseLock();
          }
        } finally {
          await file.close();
        }
        await chmod(destination, mode);
      }
    }
    const executable = checkedPath(temporary, selectedPath);
    await access(executable, constants.X_OK);
    return { executable, cleanup: () => rm(temporary, { recursive: true }) };
  } catch (error) {
    await rm(temporary, { recursive: true });
    throw error;
  }
}
