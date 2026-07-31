import type { ServiceHealth } from "../core/contracts.js";

export async function checkHttp(name: string, url: string, init?: RequestInit): Promise<ServiceHealth> {
  const started = performance.now();
  try {
    const response = await fetch(url, { ...init, signal: AbortSignal.timeout(3_000) });
    return { service: name, status: response.ok ? "ok" : "degraded", latencyMs: Math.round(performance.now() - started), detail: response.ok ? undefined : `HTTP ${response.status}`, checkedAt: new Date().toISOString() };
  } catch (error) {
    return { service: name, status: "offline", latencyMs: Math.round(performance.now() - started), detail: error instanceof Error ? error.message : "unreachable", checkedAt: new Date().toISOString() };
  }
}
