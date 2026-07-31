import type { Db } from "../core/db.js";
import { now } from "../core/db.js";
import type { EventHub } from "../core/events.js";
import type { ServiceHealth } from "../core/contracts.js";
import { checkHttp } from "../adapters/health.js";
import type { PlayerRpc } from "../adapters/player-rpc.js";

export class Reconciler {
  #timer?: NodeJS.Timeout;
  #running = false;
  constructor(private readonly db: Db, private readonly events: EventHub, private readonly player: PlayerRpc, private readonly env: Record<string, string | undefined>) {}

  start() { void this.run(); this.#timer = setInterval(() => void this.run(), 5_000); }
  stop() { if (this.#timer) clearInterval(this.#timer); }

  async run() {
    if (this.#running) return;
    this.#running = true;
    try {
      const checks = await Promise.all([
        this.player.state().then(() => ({ service: "player-agent", status: "ok", checkedAt: now() } satisfies ServiceHealth)).catch((e) => ({ service: "player-agent", status: "offline", detail: e.message, checkedAt: now() } satisfies ServiceHealth)),
        checkHttp("qBittorrent", `${this.env.QBIT_URL}/api/v2/app/version`),
        checkHttp("Radarr", `${this.env.RADARR_URL}/api/v3/system/status`, { headers: { "X-Api-Key": this.env.RADARR_API_KEY ?? "" } }),
        checkHttp("Sonarr", `${this.env.SONARR_URL}/api/v3/system/status`, { headers: { "X-Api-Key": this.env.SONARR_API_KEY ?? "" } }),
        checkHttp("Bazarr", `${this.env.BAZARR_URL ?? "http://bazarr:6767"}/api/system/status`),
      ]);
      const upsert = this.db.prepare("INSERT INTO service_health(service,status,latency_ms,detail,checked_at) VALUES (?,?,?,?,?) ON CONFLICT(service) DO UPDATE SET status=excluded.status,latency_ms=excluded.latency_ms,detail=excluded.detail,checked_at=excluded.checked_at");
      for (const status of checks) {
        const before = this.db.prepare("SELECT status FROM service_health WHERE service=?").get(status.service) as { status?: string } | undefined;
        upsert.run(status.service, status.status, status.latencyMs ?? null, status.detail ?? null, status.checkedAt);
        if (before?.status !== status.status) this.events.emit("service.health.changed", status);
      }
      try { this.events.emit("player.updated", await this.player.state()); } catch { /* recorded by health */ }
    } finally { this.#running = false; }
  }
}
