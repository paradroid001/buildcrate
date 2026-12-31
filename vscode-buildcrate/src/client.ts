import {
  BuildJob,
  BuildLog,
  BuildRequest,
  OutputListing,
  ProjectBuildOptions,
  ProjectSnapshot,
} from "./models";

interface ApiErrorBody {
  detail?: string | Array<{ msg?: string }>;
}

export class BuildcrateClient {
  private readonly baseUrl: URL;

  public constructor(baseUrl: string) {
    this.baseUrl = new URL(baseUrl);
  }

  public getProjects(): Promise<ProjectSnapshot> {
    return this.request<ProjectSnapshot>("/api/projects");
  }

  public getOptions(project: string, kit?: string, variant?: string): Promise<ProjectBuildOptions> {
    const query = new URLSearchParams();
    if (kit) {
      query.set("kit", kit);
    }
    if (variant) {
      query.set("variant", variant);
    }
    return this.request<ProjectBuildOptions>(`/api/projects/${encodeURIComponent(project)}/options`, query);
  }

  public createBuild(project: string, request: BuildRequest): Promise<BuildJob> {
    return this.request<BuildJob>(
      `/api/projects/${encodeURIComponent(project)}/build`,
      undefined,
      {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(request),
      },
    );
  }

  public getBuildLog(buildId: string, offset: number): Promise<BuildLog> {
    return this.request<BuildLog>(
      `/api/logs/${encodeURIComponent(buildId)}`,
      new URLSearchParams({ offset: String(offset) }),
    );
  }

  public getOutputs(project: string, outputPath = ""): Promise<OutputListing> {
    return this.request<OutputListing>(
      `/api/projects/${encodeURIComponent(project)}/outputs`,
      new URLSearchParams({ path: outputPath }),
    );
  }

  public async getOutputFile(project: string, outputPath: string): Promise<Response> {
    const url = new URL(`/api/projects/${encodeURIComponent(project)}/outputs/file`, this.baseUrl);
    url.search = new URLSearchParams({ path: outputPath }).toString();
    const response = await this.fetch(url);
    if (!response.ok) {
      throw new Error(this.errorText(response, await response.text()));
    }
    return response;
  }

  private async request<T>(path: string, query?: URLSearchParams, init?: RequestInit): Promise<T> {
    const url = new URL(path, this.baseUrl);
    if (query) {
      url.search = query.toString();
    }

    const response = await this.fetch(url, init);

    const text = await response.text();
    if (!response.ok) {
      throw new Error(this.errorText(response, text));
    }

    try {
      return JSON.parse(text) as T;
    } catch {
      throw new Error(`Buildcrate returned an invalid JSON response from ${url.pathname}.`);
    }
  }

  private async fetch(url: URL, init?: RequestInit): Promise<Response> {
    try {
      return await fetch(url, init);
    } catch (error) {
      throw new Error(`Cannot connect to Buildcrate at ${this.baseUrl.origin}: ${errorMessage(error)}`);
    }
  }

  private errorText(response: Response, body: string): string {
    let detail = body;
    try {
      const parsed = JSON.parse(body) as ApiErrorBody;
      if (typeof parsed.detail === "string") {
        detail = parsed.detail;
      } else if (Array.isArray(parsed.detail)) {
        detail = parsed.detail.map((item) => item.msg ?? String(item)).join("; ");
      }
    } catch {
      // Preserve the server response when it is not JSON.
    }
    return `Buildcrate request failed (${response.status} ${response.statusText})${detail ? `: ${detail}` : ""}`;
  }
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
