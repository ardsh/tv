import { StrictMode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { NavLink, BrowserRouter, Route, Routes } from "react-router";
import { QueryClient, QueryClientProvider, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Player, type TrackList } from "./api";
import { usePreferences } from "./store";
import "./styles.css";

const client = new QueryClient({ defaultOptions: { queries: { staleTime: 3_000, retry: 1, refetchOnWindowFocus: false } } });
const clock = (seconds?: number | null) => seconds == null ? "—" : `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;

function LiveEvents() {
  const queryClient = useQueryClient();
  useEffect(() => {
    const source = new EventSource("/api/v2/events");
    source.addEventListener("update", (event) => {
      const update = JSON.parse((event as MessageEvent).data) as { name: string };
      if (update.name === "player.updated") queryClient.invalidateQueries({ queryKey: ["player"] });
      if (update.name === "service.health.changed") queryClient.invalidateQueries({ queryKey: ["health"] });
    });
    return () => source.close();
  }, [queryClient]);
  return null;
}

type Run = (command: string, value?: string | number) => void;

function TrackSelect({ label, list, onSelect, empty }: { label: string; list?: TrackList; onSelect: (id: string) => void; empty: string }) {
  const items = list?.items ?? [];
  return <label className="track"><span>{label}</span>
    <select value={items.find((t) => t.current)?.id ?? ""} disabled={!items.length} onChange={(e) => onSelect(e.target.value)}>
      {items.length ? items.map((t) => <option key={t.id} value={t.id}>{t.name}</option>) : <option value="">{empty}</option>}
    </select>
    {list?.message && <small>{list.message}</small>}
  </label>;
}

function Tracks({ playing, run }: { playing: boolean; run: Run }) {
  const tracks = useQuery({ queryKey: ["tracks"], queryFn: api.tracks, enabled: playing, refetchInterval: 15_000 });
  const displays = tracks.data?.displays.items ?? [];
  return <div className="tracks">
    <TrackSelect label="Subtitles" list={tracks.data?.subtitles} empty="No subtitle tracks" onSelect={(id) => run("subtitle.select", id)}/>
    <TrackSelect label="Audio track" list={tracks.data?.audio} empty="No audio tracks" onSelect={(id) => run("audio.select", id)}/>
    {/* One monitor means there is nothing to choose. */}
    {displays.length > 1 && <label className="track"><span>Display</span>
      <select value={displays.find((d) => d.current)?.output ?? ""} onChange={(e) => run("display.select", e.target.value)}>
        {displays.map((d) => <option key={d.output} value={d.output}>{d.label}</option>)}
      </select>
    </label>}
  </div>;
}

function PlayerPanel() {
  const expanded = usePreferences((s) => s.playerExpanded);
  const setExpanded = usePreferences((s) => s.setPlayerExpanded);
  const player = useQuery({ queryKey: ["player"], queryFn: api.player, refetchInterval: 10_000 });
  const command = useMutation({ mutationFn: ({ command, value }: { command: string; value?: string | number }) => api.command(command, value), onSuccess: () => client.invalidateQueries({ queryKey: ["player"] }) });
  const state: Player | undefined = player.data;
  return <section className="player-panel">
    <button className="panel-title" onClick={() => setExpanded(!expanded)}><span className={state?.playing ? "dot on" : "dot"}/><span>TV Remote</span><span className="now">{state?.item?.name ?? "VLC is not playing"}</span><span>{expanded ? "⌃" : "⌄"}</span></button>
    {expanded && <div className="remote">
      <div className="playback"><strong>{state?.item?.name ?? "Ready for TV playback"}</strong><span>{clock(state?.position)} / {clock(state?.duration)}{state?.noSleep ? " · sleep blocked" : ""}</span></div>
      <div className="seek"><span>{clock(state?.position)}</span><input type="range" min="0" max={state?.duration ?? 100} value={state?.position ?? 0} disabled={!state?.playing || !state?.duration} onChange={(e) => command.mutate({ command: "seek", value: Number(e.target.value) })}/><span>{clock(state?.duration)}</span></div>
      <div className="controls"><button title="Back 10 seconds" onClick={() => command.mutate({ command: "back" })}>↺</button><button title="Play or pause" onClick={() => command.mutate({ command: "toggle" })}>{state?.paused ? "▶" : "⏸"}</button><button title="Forward 10 seconds" onClick={() => command.mutate({ command: "forward" })}>↻</button><button title="Toggle fullscreen" onClick={() => command.mutate({ command: "fullscreen" })}>⛶</button><span/><button title="Previous track" onClick={() => command.mutate({ command: "prev" })}>⏮</button><button title="Stop" onClick={() => command.mutate({ command: "stop" })}>■</button><button title="Next track" onClick={() => command.mutate({ command: "next" })}>⏭</button></div>
      <label className="volume">🔊 <input type="range" min="0" max="100" value={state?.systemVolume?.percent ?? 0} disabled={!state?.systemVolume?.available} onChange={(e) => command.mutate({ command: "system.volume.set", value: Number(e.target.value) })}/><span>{state?.systemVolume?.percent ?? "—"}%</span></label>
      <Tracks playing={!!state?.playing} run={(name, value) => command.mutate({ command: name, value })}/>
      {command.error && <p className="error">{command.error.message}</p>}
    </div>}
  </section>;
}

function Status() {
  const health = useQuery({ queryKey: ["health"], queryFn: api.health, refetchInterval: 30_000 });
  return <main><h1>TV Hub</h1><p className="lede">The reliable media control plane is starting up.</p><h2>System status</h2><div className="health-grid">{health.data?.services.map((service) => <article key={service.service}><span className={`status ${service.status}`}/><strong>{service.service}</strong><small>{service.status}{service.latencyMs != null ? ` · ${service.latencyMs} ms` : ""}{service.detail ? ` · ${service.detail}` : ""}</small></article>) ?? <p>Checking services…</p>}</div></main>;
}

function Placeholder({ name }: { name: string }) { return <main><h1>{name}</h1><p className="lede">This v2 route is intentionally connected to the durable API before its media view is enabled.</p></main>; }
function App() { return <><LiveEvents/><header><NavLink to="/" className="brand">TV Hub</NavLink><nav><NavLink to="/">Home</NavLink><NavLink to="/library">Library</NavLink><NavLink to="/downloads">Downloads</NavLink></nav></header><PlayerPanel/><Routes><Route path="/" element={<Status/>}/><Route path="/library" element={<Placeholder name="Library"/>}/><Route path="/downloads" element={<Placeholder name="Downloads"/>}/><Route path="*" element={<Status/>}/></Routes></>; }
createRoot(document.getElementById("root")!).render(<StrictMode><QueryClientProvider client={client}><BrowserRouter><App/></BrowserRouter></QueryClientProvider></StrictMode>);
