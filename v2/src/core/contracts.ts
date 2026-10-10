import { z } from "zod";

export const RpcRequest = z.object({
  jsonrpc: z.literal("2.0"),
  id: z.string().min(1).max(128),
  method: z.enum(["player.getState", "player.play", "player.command", "player.getSubtitles",
    "player.getAudioTracks", "player.getDisplays", "system.getHealth"]),
  params: z.record(z.string(), z.unknown()).default({}),
});

export type PlayerCommand =
  | "toggle" | "pause" | "resume" | "stop" | "back" | "forward"
  | "prev" | "next" | "seek" | "fullscreen" | "subtitle.select" | "audio.select"
  | "display.select" | "playlist.add" | "system.volume.set";

export const TrackList = z.object({
  items: z.array(z.object({ id: z.string(), name: z.string(), current: z.boolean().default(false) })).default([]),
  external: z.boolean().optional(),
  message: z.string().nullable().optional(),
});
export type TrackList = z.infer<typeof TrackList>;

export const DisplayList = z.object({
  items: z.array(z.object({
    output: z.string(), label: z.string(), primary: z.boolean().default(false),
    width: z.number(), height: z.number(), x: z.number(), y: z.number(), current: z.boolean().default(false),
  })).default([]),
  current: z.string().nullable().optional(),
  message: z.string().nullable().optional(),
});
export type DisplayList = z.infer<typeof DisplayList>;

export const PlayerState = z.object({
  playing: z.boolean(),
  paused: z.boolean().default(false),
  external: z.boolean().default(false),
  controllable: z.boolean().default(true),
  item: z.object({ name: z.string(), path: z.string().nullable().optional() }).nullable().optional(),
  position: z.number().nullable().optional(),
  duration: z.number().nullable().optional(),
  player: z.string().nullable().optional(),
  noSleep: z.boolean().default(false),
  systemVolume: z.object({ available: z.boolean(), percent: z.number().nullable(), muted: z.boolean() }).optional(),
});
export type PlayerState = z.infer<typeof PlayerState>;

export type HealthStatus = "ok" | "degraded" | "offline";
export type ServiceHealth = { service: string; status: HealthStatus; latencyMs?: number; detail?: string; checkedAt: string };

export type EventName = "player.updated" | "download.updated" | "library.updated" | "service.health.changed";
export type HubEvent = { id: number; name: EventName; at: string; data: unknown };
