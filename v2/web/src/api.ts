export type Player = { playing: boolean; paused: boolean; external: boolean; controllable: boolean; item?: { name: string; path?: string | null } | null; position?: number | null; duration?: number | null; noSleep: boolean; systemVolume?: { available: boolean; percent: number | null; muted: boolean } };
export type Health = { status: string; now: string; services: Array<{ service: string; status: "ok" | "degraded" | "offline"; latencyMs?: number; detail?: string; checkedAt: string }> };

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...init, headers: { accept: "application/json", ...init?.headers } });
  if (!response.ok) { const data = await response.json().catch(() => null); throw new Error(data?.error?.message ?? `Request failed (${response.status})`); }
  return response.json() as Promise<T>;
}
export type TrackList = { items: Array<{ id: string; name: string; current: boolean }>; external?: boolean; message?: string | null };
export type DisplayList = { items: Array<{ output: string; label: string; primary: boolean; current: boolean }>; current?: string | null; message?: string | null };
export type PlayerTracks = { subtitles: TrackList; audio: TrackList; displays: DisplayList };

export const api = {
  health: () => request<Health>("/api/v2/health"),
  player: () => request<Player>("/api/v2/player"),
  tracks: () => request<PlayerTracks>("/api/v2/player/tracks"),
  command: (command: string, value?: string | number) => request("/api/v2/player/commands", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ command, value }) }),
};
