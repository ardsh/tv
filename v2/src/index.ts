import Fastify from "fastify";
import fastifyStatic from "@fastify/static";
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { z } from "zod";
import { openDb, now } from "./core/db.js";
import { EventHub } from "./core/events.js";
import { PlayerRpc } from "./adapters/player-rpc.js";
import { Reconciler } from "./worker/reconciler.js";
import type { PlayerCommand } from "./core/contracts.js";

const env = process.env;
const port = Number(env.PORT ?? 7678);
const db = openDb(env.TV_HUB_DB ?? "/data/tvhub.sqlite");
const events = new EventHub();
const player = new PlayerRpc(env.PLAYER_RPC_URL ?? "http://host.docker.internal:7677/rpc");
const reconciler = new Reconciler(db, events, player, env);
const app = Fastify({ logger: { level: env.LOG_LEVEL ?? "info" }, requestIdLogLabel: "requestId" });

app.setErrorHandler((error, request, reply) => {
  request.log.error(error);
  reply.status(500).send({ error: { code: "INTERNAL", message: "The request could not be completed", requestId: request.id } });
});

app.get("/api/v2/health", async () => ({
  status: "ok", now: now(), services: db.prepare("SELECT service, status, latency_ms AS latencyMs, detail, checked_at AS checkedAt FROM service_health ORDER BY service").all(),
}));

app.get("/api/v2/player", async () => player.state());

// Tracks and displays change only when the user opens the remote, so they are
// deliberately a separate call rather than weighing down every state poll.
app.get("/api/v2/player/tracks", async () => {
  const [subtitles, audio, displays] = await Promise.all([player.subtitles(), player.audioTracks(), player.displays()]);
  return { subtitles, audio, displays };
});

const commandSchema = z.object({ command: z.enum(["toggle", "pause", "resume", "stop", "back", "forward", "prev", "next", "seek", "fullscreen", "subtitle.select", "audio.select", "display.select", "playlist.add", "system.volume.set"]), value: z.union([z.string(), z.number()]).optional() });
app.post("/api/v2/player/commands", async (request, reply) => {
  const body = commandSchema.parse(request.body);
  const result = await player.command(body.command as PlayerCommand, body.value);
  events.emit("player.updated", await player.state());
  reply.status(202);
  return { accepted: true, result };
});

const playSchema = z.object({ path: z.string().min(1), start: z.number().min(0).default(0), item: z.record(z.string(), z.unknown()).default({}) });
app.post("/api/v2/player/play", async (request, reply) => {
  const body = playSchema.parse(request.body);
  const result = await player.play(body.path, body.start, body.item);
  reply.status(202);
  return { accepted: true, result };
});

app.get("/api/v2/watch-progress", async () => db.prepare("SELECT media_key AS mediaKey, media_type AS mediaType, imdb_id AS imdbId, season, episode, file_path AS filePath, title, poster, position, duration, watched, updated_at AS updatedAt FROM watch_progress ORDER BY updated_at DESC").all());

const progressSchema = z.object({ mediaKey: z.string().min(1), mediaType: z.string(), imdbId: z.string().optional(), season: z.number().int().optional(), episode: z.number().int().optional(), filePath: z.string().optional(), title: z.string(), poster: z.string().optional(), position: z.number().min(0), duration: z.number().positive().optional(), watched: z.boolean().optional() });
app.put("/api/v2/watch-progress", async (request) => {
  const body = progressSchema.parse(request.body);
  db.prepare(`INSERT INTO watch_progress(media_key,media_type,imdb_id,season,episode,file_path,title,poster,position,duration,watched,updated_at)
    VALUES(@mediaKey,@mediaType,@imdbId,@season,@episode,@filePath,@title,@poster,@position,@duration,@watched,@updatedAt)
    ON CONFLICT(media_key) DO UPDATE SET position=excluded.position,duration=COALESCE(excluded.duration,watch_progress.duration),watched=excluded.watched,updated_at=excluded.updated_at`).run({ ...body, watched: Number(body.watched ?? false), updatedAt: now() });
  events.emit("library.updated", { mediaKey: body.mediaKey });
  return { ok: true };
});

app.get("/api/v2/events", async (request, reply) => {
  const since = Number((request.query as { since?: string }).since ?? 0);
  reply.raw.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache", connection: "keep-alive" });
  const send = (event: unknown) => reply.raw.write(`event: update\ndata: ${JSON.stringify(event)}\n\n`);
  for (const event of events.since(since)) send(event);
  const unsubscribe = events.subscribe(send);
  const heartbeat = setInterval(() => reply.raw.write(": heartbeat\n\n"), 15_000);
  request.raw.on("close", () => { clearInterval(heartbeat); unsubscribe(); });
  return reply;
});

const webRoot = resolve(process.cwd(), "web/dist");
if (existsSync(webRoot)) {
  await app.register(fastifyStatic, { root: webRoot, prefix: "/" });
  app.setNotFoundHandler((request, reply) => request.raw.url?.startsWith("/api/")
    ? reply.code(404).send({ error: { code: "NOT_FOUND", message: "Unknown API route" } })
    : reply.sendFile("index.html"));
}

async function main() {
  reconciler.start();
  await app.listen({ port, host: "0.0.0.0" });
}
void main();

for (const signal of ["SIGINT", "SIGTERM"] as const) process.on(signal, () => {
  reconciler.stop(); db.close(); void app.close().finally(() => process.exit(0));
});
