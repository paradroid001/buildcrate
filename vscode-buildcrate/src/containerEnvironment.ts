export function parseContainerEnvironment(content: string): Record<string, string> {
  const parsed: unknown = JSON.parse(content);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("The Buildcrate attach environment must be an object.");
  }
  const entries: Array<[string, string]> = [];
  for (const [name, value] of Object.entries(parsed)) {
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name) || typeof value !== "string" || value.includes("\0")) {
      throw new Error(`Invalid Buildcrate attach environment variable: ${name}`);
    }
    entries.push([name, value]);
  }
  return Object.fromEntries(entries);
}
