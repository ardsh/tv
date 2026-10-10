import { randomUUID } from "node:crypto";
import { DisplayList, PlayerState, RpcRequest, TrackList, type PlayerCommand } from "../core/contracts.js";
import { UpstreamError, fetchJson } from "../core/http.js";

type RpcResponse = { jsonrpc: "2.0"; id: string; result?: unknown; error?: { code: number; message: string; data?: unknown } };

export class PlayerRpc {
  constructor(private readonly endpoint: string) {}

  async call<T>(method: z.infer<typeof RpcRequest>["method"], params: Record<string, unknown> = {}): Promise<T> {
    const request = RpcRequest.parse({ jsonrpc: "2.0", id: randomUUID(), method, params });
    const response = await fetchJson<RpcResponse>("player-agent", this.endpoint, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(request),
    }, 2_500);
    if (response.jsonrpc !== "2.0" || response.id !== request.id) throw new UpstreamError("player-agent", "invalid JSON-RPC response");
    if (response.error) throw new UpstreamError("player-agent", response.error.message);
    return response.result as T;
  }

  async state() { return PlayerState.parse(await this.call("player.getState")); }
  async subtitles() { return TrackList.parse(await this.call("player.getSubtitles")); }
  async audioTracks() { return TrackList.parse(await this.call("player.getAudioTracks")); }
  async displays() { return DisplayList.parse(await this.call("player.getDisplays")); }
  async command(command: PlayerCommand, value?: string | number) {
    return this.call("player.command", { command, ...(value !== undefined ? { value } : {}) });
  }
  async play(path: string, start: number, item: Record<string, unknown>) {
    return this.call("player.play", { path, start, item });
  }
}

// z is only required as a type-level input above; keep the JSON-RPC method list
// centralised in the contract rather than duplicating string literals in routes.
import { z } from "zod";
