import * as path from "path";
import { OutputEntry, ProjectStatus } from "./models";

const SKIPPED_OUTPUT_DIRECTORIES = new Set([
  ".git",
  ".zig-cache",
  "CMakeFiles",
  "Testing",
  "_deps",
  "catch2",
  "cmake_install.cmake",
]);

const NON_EXECUTABLE_EXTENSIONS = new Set([
  ".a",
  ".bc",
  ".c",
  ".cc",
  ".cmake",
  ".cpp",
  ".cxx",
  ".d",
  ".dat",
  ".dll",
  ".dylib",
  ".h",
  ".hpp",
  ".html",
  ".inl",
  ".js",
  ".json",
  ".lib",
  ".log",
  ".map",
  ".o",
  ".obj",
  ".pdb",
  ".png",
  ".py",
  ".so",
  ".txt",
  ".wasm",
  ".xml",
  ".yaml",
  ".yml",
]);

export function normalizePath(value: string): string {
  const normalized = path.resolve(value).replaceAll("\\", "/");
  return normalized.endsWith("/") && normalized.length > 1 ? normalized.slice(0, -1) : normalized;
}

export function findMatchingProject(projects: ProjectStatus[], workspacePaths: string[]): ProjectStatus | undefined {
  const normalizedWorkspacePaths = workspacePaths.map(normalizePath);
  return projects.find((project) => {
    if (!project.source_target) {
      return false;
    }
    const target = normalizePath(project.source_target);
    return normalizedWorkspacePaths.some((workspacePath) => workspacePath === target);
  });
}

export function shouldVisitOutputDirectory(entry: OutputEntry): boolean {
  return entry.directory && !SKIPPED_OUTPUT_DIRECTORIES.has(entry.name);
}

export function isExecutableCandidate(entry: OutputEntry): boolean {
  if (entry.directory || entry.name.startsWith(".")) {
    return false;
  }

  const extension = path.extname(entry.name).toLowerCase();
  if (NON_EXECUTABLE_EXTENSIONS.has(extension)) {
    return false;
  }

  return extension === "" || extension === ".exe" || extension === ".com" || extension === ".out";
}

export function shellCommand(executable: string, workingDirectory: string, args: string[], platform = process.platform): string {
  const quote = platform === "win32" ? quotePowerShell : quotePosixShell;
  const command = [quote(executable), ...args.map(quote)].join(" ");
  return platform === "win32"
    ? `Set-Location -LiteralPath ${quote(workingDirectory)}; & ${command}`
    : `cd -- ${quote(workingDirectory)} && ${command}`;
}

function quotePosixShell(value: string): string {
  return `'${value.replaceAll("'", "'\"'\"'")}'`;
}

function quotePowerShell(value: string): string {
  return `'${value.replaceAll("'", "''")}'`;
}
