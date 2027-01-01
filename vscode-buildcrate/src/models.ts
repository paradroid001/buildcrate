export interface ProjectStatus {
  name: string;
  configuration_directory: string;
  source_directory: string;
  source_target: string | null;
  source_available: boolean;
  output_directory: string;
  build_system: string | null;
  buildable: boolean;
  kits: string[];
  variants: string[];
  configuration_error: string | null;
  git_branch: string | null;
  git_commit: string | null;
  git_dirty: boolean;
}

export interface ProjectSnapshot {
  generated_at: string;
  projects_root: string;
  projects: ProjectStatus[];
}

export interface ProjectBuildOptions {
  kits: string[];
  variants: string[];
  targets: string[];
  selected_kit: string;
  selected_variant: string;
  error: string | null;
}

export interface BuildRequest {
  kit: string;
  variant: string;
  target: string;
  run_tests: boolean;
}

export type BuildStatus = "queued" | "running" | "succeeded" | "failed" | "interrupted";

export interface BuildJob {
  id: string;
  project: string;
  kit: string;
  variant: string;
  target: string;
  run_tests: boolean;
  status: BuildStatus;
  output_directory: string;
  commands: string[][];
  return_code: number | null;
  created_at: string;
  finished_at: string | null;
}

export interface BuildLog {
  id: string;
  status: BuildStatus;
  log: string;
  offset: number;
  next_offset: number;
  finished: boolean;
  return_code: number | null;
  tests?: unknown | null;
}

export interface OutputEntry {
  name: string;
  path: string;
  directory: boolean;
  size: number | null;
}

export interface OutputListing {
  project: string;
  path: string;
  entries: OutputEntry[];
}
