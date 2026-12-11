// The API validates every payload against the JSON Schemas before it leaves the server.
// biome-ignore lint/suspicious/noExplicitAny: typing each response here would only duplicate those schemas
export type Json = any;

const CACHE_MS = 5_000;

const cache = new Map<string, { startedAt: number; response: Promise<Json> }>();

export async function fetchJson(path: string, init?: RequestInit): Promise<Json> {
  const response = await fetch(path, { ...init, headers: { accept: "application/json", ...init?.headers } });
  const body = await response.json().catch(() => null);

  if (!response.ok) {
    throw new Error(body?.error?.message ?? response.statusText);
  }

  return body;
}

export function loadJson(path: string): Promise<Json> {
  const cached = cache.get(path);

  if (cached && Date.now() - cached.startedAt < CACHE_MS) {
    return cached.response;
  }

  const response = fetchJson(path);
  cache.set(path, { startedAt: Date.now(), response });
  response.catch(() => cache.delete(path));

  return response;
}

export function clearJsonCache() {
  cache.clear();
}

export function buildPath(path: string, params: Record<string, string | number | null | undefined>): string {
  const query = new URLSearchParams();

  for (const [name, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") {
      query.set(name, String(value));
    }
  }

  return query.size > 0 ? `${path}?${query}` : path;
}

export function validPayloads(response: Json): Json[] {
  return response.items.map((item: Json) => item.payload).filter(Boolean);
}
