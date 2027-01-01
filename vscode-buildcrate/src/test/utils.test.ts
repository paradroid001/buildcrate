import assert from "node:assert/strict";
import test from "node:test";
import { ProjectStatus } from "../models";
import {
  findMatchingProject,
  isExecutableCandidate,
  shellCommand,
  shouldVisitOutputDirectory,
} from "../utils";

const project = (name: string, sourceTarget: string | null): ProjectStatus => ({
  name,
  configuration_directory: "/conf",
  source_directory: "/projects/src",
  source_target: sourceTarget,
  source_available: true,
  output_directory: "/out",
  build_system: "cmake",
  buildable: true,
  kits: ["linux"],
  variants: ["Debug"],
  configuration_error: null,
  git_branch: "main",
  git_commit: "abcdef123456",
  git_dirty: false,
});

test("matches a project by normalized workspace path", () => {
  assert.equal(
    findMatchingProject(
      [project("other", "/source/other"), project("myriad", "/source/gamedev/Myriad/")],
      ["/source/gamedev/Myriad"],
    )?.name,
    "myriad",
  );
});

test("identifies executable build outputs and excludes build metadata", () => {
  assert.equal(isExecutableCandidate({ name: "MyriadEditor", path: "linux/Debug/MyriadEditor", directory: false, size: 1 }), true);
  assert.equal(isExecutableCandidate({ name: "Game.exe", path: "windows/Debug/Game.exe", directory: false, size: 1 }), true);
  assert.equal(isExecutableCandidate({ name: "compile_commands.json", path: "linux/Debug/compile_commands.json", directory: false, size: 1 }), false);
  assert.equal(isExecutableCandidate({ name: "CMakeFiles", path: "linux/Debug/CMakeFiles", directory: true, size: null }), false);
});

test("skips CMake-generated directories", () => {
  assert.equal(shouldVisitOutputDirectory({ name: "CMakeFiles", path: "linux/Debug/CMakeFiles", directory: true, size: null }), false);
  assert.equal(shouldVisitOutputDirectory({ name: "Editor", path: "linux/Debug/Editor", directory: true, size: null }), true);
});

test("quotes POSIX executable paths and arguments", () => {
  assert.equal(
    shellCommand("/out/it's/My Game", "/out/it's", ["hello world", "a'b"], "linux"),
    `cd -- '/out/it'"'"'s' && '/out/it'"'"'s/My Game' 'hello world' 'a'"'"'b'`,
  );
});
