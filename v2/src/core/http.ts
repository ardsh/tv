export class UpstreamError extends Error {
  constructor(readonly service: string, message: string, readonly status?: number) { super(message); }
}

export async function fetchJson<T>(service: string, url: string, init: RequestInit = {}, timeoutMs = 4_000): Promise<T> {
  const signal = AbortSignal.timeout(timeoutMs);
  let response: Response;
  try { response = await fetch(url, { ...init, signal, headers: { accept: "application/json", ...init.headers } }); }
  catch (error) { throw new UpstreamError(service, error instanceof Error ? error.message : "request failed"); }
  if (!response.ok) throw new UpstreamError(service, `HTTP ${response.status}`, response.status);
  try { return await response.json() as T; }
  catch { throw new UpstreamError(service, "invalid JSON response", response.status); }
}
