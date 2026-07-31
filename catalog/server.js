#!/usr/bin/env node
// Stremio-catalogs bridge: browse Stremio addon catalogs (Cinemeta + any community
// addon in addons.json), click → add to Radarr/Sonarr (which download via qBittorrent
// and land in Jellyfin), stream finished files in place. No deps — Node 20 http + fetch.
const http = require("http");
const fs = require("fs");
const path = require("path");

const PORT = Number(process.env.PORT || 7676);
const RADARR = { url: process.env.RADARR_URL || "http://localhost:7878", key: process.env.RADARR_API_KEY };
const SONARR = { url: process.env.SONARR_URL || "http://localhost:8989", key: process.env.SONARR_API_KEY };
const QUALITY_PROFILE = process.env.QUALITY_PROFILE || "HD - 720p/1080p"; // by name, falls back to first
const PLAYER_AGENT = process.env.PLAYER_AGENT_URL || "http://host.docker.internal:7677";
const ADDONS_FILE = path.join(__dirname, "addons.json");
const WATCH_FILE = path.join(__dirname, "watch.json"); // resume positions + history
const DIRECT_FILE = path.join(__dirname, "direct-downloads.json"); // Torrentio → title association
const MEDIA_ROOT = "/data/Media";
// Kept in code deliberately: Torrentio is a stream-only addon, so putting its
// manifest in addons.json alone cannot make it appear in catalog shelves.
const TORRENTIO = "https://torrentio.strem.fun/qualityfilter=unknown,cam,scr,other,480p,4k,threed,dolbyvisionwithhdr,brremux,hdrall,dolbyvision";

// ---------- arr helpers ----------
async function arr(svc, p, method = "GET", body) {
  const res = await fetch(svc.url + p, {
    method,
    headers: { "X-Api-Key": svc.key, "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  const json = text ? JSON.parse(text) : null;
  if (!res.ok) throw new Error(`${method} ${p} → ${res.status}: ${JSON.stringify(json)?.slice(0, 300)}`);
  return json;
}

async function pickDefaults(svc) {
  const [roots, profiles] = await Promise.all([arr(svc, "/api/v3/rootfolder"), arr(svc, "/api/v3/qualityprofile")]);
  const profile = profiles.find((p) => p.name === QUALITY_PROFILE) || profiles[0];
  return { rootFolderPath: roots[0].path, qualityProfileId: profile.id };
}

// ---------- addon catalogs ----------
let addonUrls = JSON.parse(fs.readFileSync(ADDONS_FILE, "utf8"));
let rowsCache = null; // [{addonBase, addonName, type, id, name}]
// Remote addon and indexer requests are the slowest part of the experience.  Keep
// a small in-memory cache (including an in-flight promise) so opening the same
// picker twice never makes Prowlarr search again, and so one user action cannot
// fan out into duplicate searches.
const requestCache = new Map();
async function cached(key, ttl, fn) {
  const now = Date.now(), hit = requestCache.get(key);
  if (hit && hit.until > now) return hit.value;
  const pending = Promise.resolve().then(fn);
  requestCache.set(key, { until: now + ttl, value: pending });
  try {
    const value = await pending;
    requestCache.set(key, { until: Date.now() + ttl, value });
    return value;
  } catch (e) {
    requestCache.delete(key); // never cache a transient addon/indexer failure
    throw e;
  }
}

async function loadRows() {
  const rows = [];
  for (const manifestUrl of addonUrls) {
    try {
      const manifest = await (await fetch(manifestUrl)).json();
      const base = manifestUrl.replace(/\/manifest\.json$/, "");
      for (const c of manifest.catalogs || []) {
        if (!["movie", "series"].includes(c.type)) continue;
        // Skip only catalogs needing input we can't provide. genre/search/skip are fine:
        // even where genre is "required" (Cinemeta's year/New), the bare endpoint works.
        if ((c.extra || []).some((e) => e.isRequired && !["genre", "search", "skip"].includes(e.name))) continue;
        rows.push({ addonBase: base, addonName: manifest.name, type: c.type, id: c.id, name: c.name });
      }
    } catch (e) {
      console.error(`addon ${manifestUrl}: ${e.message}`);
    }
  }
  rowsCache = rows;
  return rows;
}

function mapMeta(m) {
  const imdbId = m.imdb_id || (String(m.id).startsWith("tt") ? m.id : null);
  return {
    imdbId, type: m.type, name: m.name, poster: m.poster,
    year: m.releaseInfo || m.year || "", rating: m.imdbRating || "",
    description: m.description || "", genres: m.genres || m.genre || [],
  };
}

async function fetchCatalog(addonBase, type, id, extra) {
  const qs = Object.entries(extra).filter(([, v]) => v).map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");
  const url = `${addonBase}/catalog/${type}/${id}${qs ? "/" + qs : ""}.json`;
  // Catalog rows change slowly; searches are cached longer because their contents
  // are immutable enough for a browsing session and can otherwise take 30 seconds.
  return cached(`catalog:${url}`, extra.search ? 60 * 60_000 : 20 * 60_000, async () => {
    const d = await (await fetch(url)).json();
    return (d.metas || []).map(mapMeta);
  });
}

// Full meta incl. episode list (Cinemeta /meta/series/tt….json → meta.videos)
async function fetchFullMeta(addonBase, type, id) {
  return cached(`meta:${addonBase}:${type}:${id}`, 24 * 60 * 60_000, async () => {
  const d = await (await fetch(`${addonBase}/meta/${type}/${id}.json`)).json();
  const m = d.meta || {};
  return {
    ...mapMeta(m),
    videos: (m.videos || [])
      .filter((v) => v.season != null)
      .map((v) => ({
        season: v.season, episode: v.episode ?? v.number,
        name: v.name || v.title || `Episode ${v.episode ?? v.number}`,
        released: v.released ? v.released.slice(0, 10) : "",
        overview: v.overview || "",
      })),
  };
  });
}

// ---------- library/download state ----------
async function findSeries(imdbId) {
  return (await arr(SONARR, "/api/v3/series")).find((s) => s.imdbId === imdbId);
}
async function findMovie(imdbId) {
  return (await arr(RADARR, "/api/v3/movie")).find((m) => m.imdbId === imdbId);
}

// Coarse state for poster badges, keyed by imdb id
async function state() {
  const out = {};
  const [movies, mQueue] = await Promise.all([
    arr(RADARR, "/api/v3/movie"),
    arr(RADARR, "/api/v3/queue?pageSize=500"),
  ]);
  const movieById = new Map(movies.map((m) => [m.id, m]));
  for (const m of movies) if (m.imdbId) out[m.imdbId] = { status: m.hasFile ? "library" : "wanted" };
  for (const r of mQueue.records || []) {
    const m = movieById.get(r.movieId);
    if (m?.imdbId) out[m.imdbId] = { status: "downloading", progress: r.size ? 1 - r.sizeleft / r.size : 0 };
  }
  const [series, sQueue] = await Promise.all([
    arr(SONARR, "/api/v3/series"),
    arr(SONARR, "/api/v3/queue?pageSize=500"),
  ]);
  const downloadingSeries = new Set((sQueue.records || []).map((r) => r.seriesId));
  for (const s of series) {
    if (!s.imdbId) continue;
    out[s.imdbId] = downloadingSeries.has(s.id)
      ? { status: "downloading" }
      : { status: (s.statistics?.episodeFileCount || 0) > 0 ? "library" : "wanted" };
  }
  // Torrentio bypasses Arr's queue. Keep explicit associations for new grabs,
  // then use a conservative title match to recognise downloads made before
  // this tracking existed (such as the current Enola Holmes download).
  const direct = fs.existsSync(DIRECT_FILE) ? JSON.parse(fs.readFileSync(DIRECT_FILE, "utf8")) : {};
  const all = await qbit("/api/v2/torrents/info?filter=all");
  const torrents = all.ok ? await all.json() : [];
  const norm = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, "");
  for (const [hash, d] of Object.entries(direct)) {
    const t = torrents.find((x) => x.hash === hash);
    if (t && d.imdbId) out[d.imdbId] = { status: t.progress >= 1 ? "library" : "downloading", progress: t.progress, torrentHash: hash, direct: true };
  }
  for (const m of movies) {
    if (!m.imdbId || out[m.imdbId]?.direct) continue;
    const title = norm(m.title);
    const t = torrents.find((x) => x.progress < 1 && title.length > 5 && norm(x.name).includes(title));
    if (t) out[m.imdbId] = { status: "downloading", progress: t.progress, torrentHash: t.hash, direct: true };
  }
  return out;
}

// Per-episode state for one series: {"1x3": {status, progress}}
async function seriesState(imdbId) {
  const s = await findSeries(imdbId);
  if (!s) return { inSonarr: false, episodes: {} };
  const [eps, queue] = await Promise.all([
    arr(SONARR, `/api/v3/episode?seriesId=${s.id}`),
    arr(SONARR, "/api/v3/queue?pageSize=500"),
  ]);
  const dl = new Map();
  for (const r of queue.records || [])
    if (r.episodeId) dl.set(r.episodeId, r.size ? 1 - r.sizeleft / r.size : 0);
  const episodes = {};
  for (const e of eps) {
    const key = `${e.seasonNumber}x${e.episodeNumber}`;
    const base = dl.has(e.id)
      ? { status: "downloading", progress: dl.get(e.id) }
      : e.hasFile ? { status: "library" }
      : e.monitored ? { status: "wanted" }
      : { status: "none" };
    // Sonarr's TVDB metadata is fresher than Cinemeta's cache (episode titles/air
    // dates often still "TBA" there) — pass it along so the UI can prefer it.
    episodes[key] = { ...base, title: e.title || "", air: (e.airDateUtc || "").slice(0, 10) };
  }
  return { inSonarr: true, episodes };
}

// ---------- sources (interactive search) & grab ----------
// NOTHING is ever monitored or auto-searched. Titles are added to the arrs as
// unmonitored bookkeeping entries only (so grabs import + get renamed for Jellyfin);
// the ONLY way anything downloads is the user picking an exact release in /api/grab.

async function ensureMovie(imdbId) {
  let m = await findMovie(imdbId);
  if (m) return m;
  const [hit] = await arr(RADARR, `/api/v3/movie/lookup?term=imdb:${imdbId}`);
  if (!hit) throw new Error(`Radarr found nothing for ${imdbId}`);
  const defaults = await pickDefaults(RADARR);
  return arr(RADARR, "/api/v3/movie", "POST", {
    ...hit, ...defaults, monitored: false, addOptions: { searchForMovie: false },
  });
}

async function ensureSeries(imdbId) {
  let s = await findSeries(imdbId);
  if (s) return s;
  const [hit] = await arr(SONARR, `/api/v3/series/lookup?term=imdb:${imdbId}`);
  if (!hit) throw new Error(`Sonarr found nothing for ${imdbId}`);
  const defaults = await pickDefaults(SONARR);
  s = await arr(SONARR, "/api/v3/series", "POST", {
    ...hit, ...defaults, monitored: false,
    addOptions: { monitor: "none", searchForMissingEpisodes: false },
  });
  for (let i = 0; i < 20; i++) { // wait for Sonarr to sync the episode list
    if ((await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`)).length) break;
    await new Promise((r) => setTimeout(r, 1500));
  }
  return s;
}

const mapRelease = (r) => ({
  guid: r.guid, indexerId: r.indexerId, indexer: r.indexer, title: r.title,
  infoHash: r.infoHash || "", quality: r.quality?.quality?.name || "", size: r.size,
  seeders: r.seeders ?? null, leechers: r.leechers ?? null, age: r.age,
  rejected: !!r.rejected, rejections: r.rejections || [],
});
const bySeeders = (a, b) => (b.seeders || 0) - (a.seeders || 0);

// The same torrent shows up on several indexers — merge by infohash (fallback:
// normalized title + size), keep the entry with the most seeders, list all indexers.
function dedupeReleases(rels) {
  const seen = new Map();
  for (const r of rels) {
    const key = r.infoHash ||
      `${r.title.toLowerCase().replace(/[^a-z0-9]+/g, "")}|${Math.round((r.size || 0) / 1e6)}`;
    const prev = seen.get(key);
    if (!prev) seen.set(key, { ...r, indexers: [r.indexer] });
    else {
      if (!prev.indexers.includes(r.indexer)) prev.indexers.push(r.indexer);
      if ((r.seeders || 0) > (prev.seeders || 0))
        Object.assign(prev, { guid: r.guid, indexerId: r.indexerId, indexer: r.indexer,
                              seeders: r.seeders, leechers: r.leechers, rejected: r.rejected });
    }
  }
  return [...seen.values()];
}

async function sources(q) {
  if (q.provider === "torrentio") return { releases: await torrentioSources(q), cached: false };
  const key = `sources:${q.type}:${q.imdbId}:${q.season || ""}:${q.episode || ""}`;
  // Availability changes rapidly. Catalogs can stay cached for many minutes,
  // but a source list must be fresh enough that its first result is meaningful.
  return cached(key, 2 * 60_000, async () => {
  const torrentio = torrentioSources(q).catch((e) => { console.error("torrentio:", e.message); return []; });
  if (q.type === "movie") {
    const m = await ensureMovie(q.imdbId);
    const rel = await arr(RADARR, `/api/v3/release?movieId=${m.id}`);
    return { releases: [...dedupeReleases(rel.map(mapRelease)), ...(await torrentio)].sort(bySeeders), cached: false };
  }
  const s = await ensureSeries(q.imdbId);
  const eps = await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`);
  const ep = eps.find((e) => e.seasonNumber === +q.season && e.episodeNumber === +q.episode);
  if (!ep) throw new Error(`S${q.season}E${q.episode} not in Sonarr yet — try again in a moment`);
  const rel = await arr(SONARR, `/api/v3/release?episodeId=${ep.id}`);
  return { releases: [...dedupeReleases(rel.map(mapRelease)), ...(await torrentio)].sort(bySeeders), cached: false };
  });
}

// Torrentio resolves a Stremio episode ID to torrent files itself. Its fileIdx
// is the key difference from a plain indexer search: season packs can point at
// the exact requested episode, which qBittorrent then prioritises below.
async function torrentioSources(q) {
  const id = q.type === "movie" ? q.imdbId : `${q.imdbId}:${q.season}:${q.episode}`;
  const type = q.type === "movie" ? "movie" : "series";
  const d = await (await fetch(`${TORRENTIO}/stream/${type}/${id}.json`)).json();
  return (d.streams || []).filter((s) => s.infoHash && Number.isInteger(s.fileIdx)).map((s) => {
    const title = (s.title || s.name || "Torrentio source").replace(/\n/g, " · ");
    const peers = +(title.match(/👤\s*([\d,]+)/)?.[1] || "0").replace(/,/g, "");
    const sizeText = title.match(/💾\s*([^·⚙]+)/)?.[1]?.trim() || "";
    return { torrentio: true, infoHash: s.infoHash, fileIdx: s.fileIdx,
      title: s.behaviorHints?.filename || title, quality: (s.name || "Torrentio").replace(/\n/g, " "),
      seeders: peers, size: 0, sizeText, indexer: "Torrentio", indexers: ["Torrentio"] };
  });
}

// Grab exactly one user-chosen release; the arr sends it to qBittorrent and imports it.
async function grab(type, guid, indexerId) {
  const svc = type === "movie" ? RADARR : SONARR;
  const result = await arr(svc, "/api/v3/release", "POST", { guid, indexerId });
  kickSequentialEnforcement(); // Arr hands the torrent to qBittorrent asynchronously
  return result;
}

async function grabTorrentio(infoHash, fileIdx, association = {}) {
  if (!/^[a-f0-9]{40}$/i.test(infoHash) || !Number.isInteger(+fileIdx) || +fileIdx < 0)
    throw new Error("invalid Torrentio source");
  // A stable per-torrent folder makes these direct downloads visible in Library
  // without involving Sonarr/Radarr's import rules.
  const savepath = `/data/Media/Torrentio/${infoHash.toLowerCase()}`;
  const added = await qbit("/api/v2/torrents/add", {
    urls: `magnet:?xt=urn:btih:${infoHash}`, savepath, autoTMM: "false",
  });
  if (!added.ok) throw new Error(`qBittorrent add failed (${added.status})`);
  const hash = infoHash.toLowerCase();
  const direct = fs.existsSync(DIRECT_FILE) ? JSON.parse(fs.readFileSync(DIRECT_FILE, "utf8")) : {};
  direct[hash] = { ...association, hash, addedAt: Date.now() };
  fs.writeFileSync(DIRECT_FILE, JSON.stringify(direct, null, 2));
  // Magnet metadata is not needed to set these torrent-level flags. Apply them
  // before waiting for the file list, so the first playable bytes arrive first.
  await makeSequential(hash);
  // Metadata has to arrive before qBittorrent exposes file indexes. Retry in
  // the background; while that happens sequential+first-piece priority keeps
  // startup quick, then every non-episode file is explicitly skipped.
  const choose = async (tries = 24) => {
    try {
      const r = await qbit(`/api/v2/torrents/files?hash=${hash}`);
      const files = r.ok ? await r.json() : [];
      if (files.length) {
        const all = files.map((_, i) => i).filter((i) => i !== +fileIdx).join("|");
        if (all) await qbit("/api/v2/torrents/filePrio", { hash, id: all, priority: "0" });
        await qbit("/api/v2/torrents/filePrio", { hash, id: String(fileIdx), priority: "7" });
        return;
      }
    } catch {}
    if (tries) setTimeout(() => choose(tries - 1), 2500);
  };
  choose();
  return { hash };
}

// ---------- qBittorrent: force sequential download on everything ----------
// Sequential + first/last-piece priority is what makes watch-while-downloading work.
const QBIT = {
  url: process.env.QBIT_URL || "http://localhost:8081",
  user: process.env.QBIT_USER, pass: process.env.QBIT_PASS,
};
let qbitCookie = null;
async function qbit(p, params) {
  const doReq = () => fetch(QBIT.url + p, {
    method: params ? "POST" : "GET",
    headers: { Cookie: qbitCookie || "", ...(params && { "Content-Type": "application/x-www-form-urlencoded" }) },
    body: params ? new URLSearchParams(params) : undefined,
  });
  let res = await doReq();
  if (res.status === 403 || res.status === 401) {
    const login = await fetch(QBIT.url + "/api/v2/auth/login", {
      method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ username: QBIT.user, password: QBIT.pass }),
    });
    qbitCookie = (login.headers.get("set-cookie") || "").split(";")[0] || null;
    res = await doReq();
  }
  return res;
}

// Speed strategy: keep a fresh public-tracker list applied to every torrent — far more
// peers on public swarms. Refreshed daily from ngosang/trackerslist; private torrents skipped.
const TRACKERS_URL = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt";
let trackerList = "";
async function refreshTrackers() {
  try {
    trackerList = (await (await fetch(TRACKERS_URL)).text()).trim();
    await qbit("/api/v2/app/setPreferences", {
      json: JSON.stringify({ add_trackers_enabled: true, add_trackers: trackerList }),
    });
    console.log(`trackers refreshed: ${trackerList.split("\n").filter(Boolean).length} in list`);
  } catch (e) { console.error("trackers:", e.message); }
}
setInterval(refreshTrackers, 24 * 3600 * 1000);
refreshTrackers();

const trackersInjected = new Set();
async function makeSequential(hash) {
  const r = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(hash)}`);
  const [t] = r.ok ? await r.json() : [];
  if (!t) return false; // qBittorrent has not registered an Arr handoff yet
  if (!t.seq_dl) await qbit("/api/v2/torrents/toggleSequentialDownload", { hashes: t.hash });
  if (!t.f_l_piece_prio) await qbit("/api/v2/torrents/toggleFirstLastPiecePrio", { hashes: t.hash });
  return true;
}
async function enforceSequential() {
  try {
    const res = await qbit("/api/v2/torrents/info?filter=all");
    if (!res.ok) return;
    for (const t of await res.json()) {
      if (t.progress < 1) await makeSequential(t.hash);
      // top up trackers on torrents already running (new ones get them via add_trackers)
      if (trackerList && !t.private && !trackersInjected.has(t.hash)) {
        trackersInjected.add(t.hash);
        await qbit("/api/v2/torrents/addTrackers", { hash: t.hash, urls: trackerList });
      }
    }
  } catch (e) { console.error("qbit sequential:", e.message); }
}
function kickSequentialEnforcement() {
  // The first run catches a fast handoff; later short retries cover Arr's queue
  // and qBittorrent's metadata phase without waiting for the 15-second safety pass.
  [0, 500, 1500, 3000, 6000].forEach((delay) => setTimeout(enforceSequential, delay));
}
setInterval(enforceSequential, 15000);
enforceSequential();

// ---------- streaming ----------
// Serves the imported file when done, or the in-progress file straight from the
// download dir (works because downloads are sequential).
function pickVideo(p) {
  if (fs.statSync(p).isFile()) return p;
  const vids = fs.readdirSync(p, { recursive: true })
    .map((f) => path.join(p, f))
    .filter((f) => /\.(mp4|mkv|avi|webm|m4v)$/i.test(f) && fs.existsSync(f) && fs.statSync(f).isFile())
    .sort((a, b) => fs.statSync(b).size - fs.statSync(a).size);
  if (!vids.length) throw new Error("no video file yet");
  return vids[0];
}

async function mediaPath(q) {
  if (q.type === "file") return libraryPath(q.file);
  if (q.type === "movie") {
    const m = await findMovie(q.imdbId);
    if (m?.movieFile?.path) return m.movieFile.path; // /data/… — same mount in this container
    if (m) {
      const queue = await arr(RADARR, "/api/v3/queue?pageSize=500");
      const r = (queue.records || []).find((x) => x.movieId === m.id && x.outputPath);
      if (r) return pickVideo(r.outputPath);
    }
    throw new Error("no file yet");
  }
  const s = await findSeries(q.imdbId);
  if (!s) throw new Error("series not in library");
  const eps = await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`);
  const ep = eps.find((e) => e.seasonNumber === +q.season && e.episodeNumber === +q.episode);
  if (!ep) throw new Error("episode not found");
  if (ep.hasFile) return (await arr(SONARR, `/api/v3/episodefile/${ep.episodeFileId}`)).path;
  const queue = await arr(SONARR, "/api/v3/queue?pageSize=500");
  const r = (queue.records || []).find((x) => x.episodeId === ep.id && x.outputPath);
  if (r) return pickVideo(r.outputPath);
  throw new Error("episode has no file yet");
}

function libraryPath(rel) {
  if (!rel || typeof rel !== "string") throw new Error("missing library file");
  const p = path.resolve(MEDIA_ROOT, rel);
  if (!p.startsWith(MEDIA_ROOT + path.sep) || !fs.existsSync(p) || !fs.statSync(p).isFile())
    throw new Error("library file not found");
  return p;
}
const VIDEO = /\.(mp4|mkv|avi|webm|m4v)$/i;
let libraryCache = null;
const tidyName = (s) => s.replace(VIDEO, "").replace(/[._]+/g, " ").replace(/\s+/g, " ").trim();
function sharedPrefix(names) {
  if (names.length < 2) return "";
  const words = names.map((name) => tidyName(name).toLowerCase().split(" "));
  const common = [];
  for (let i = 0; ; i++) {
    const word = words[0][i];
    if (!word || !words.every((row) => row[i] === word)) break;
    common.push(word);
  }
  // Folders isolate a title/season, so even a one-word shared prefix ("Dark",
  // "Friends") is useful noise to remove from every card.
  return common.join(" ");
}
function displayFileName(base, prefix) {
  const clean = tidyName(base);
  const episode = clean.match(/\bS(\d{1,2})\s*E(\d{1,3})\b/i) || clean.match(/\b(\d{1,2})x(\d{1,3})\b/i);
  let rest = prefix && clean.toLowerCase().startsWith(prefix + " ") ? clean.slice(prefix.length).trim() : clean;
  if (episode) {
    const code = `S${String(episode[1]).padStart(2, "0")}E${String(episode[2]).padStart(2, "0")}`;
    rest = rest.replace(episode[0], "").replace(/^[-–— ]+/, "").trim();
    return rest ? `${code} · ${rest}` : code;
  }
  return rest || clean;
}
function library() {
  if (libraryCache && libraryCache.until > Date.now()) return libraryCache.items;
  const raw = fs.readdirSync(MEDIA_ROOT, { recursive: true })
    .filter((rel) => VIDEO.test(rel))
    .map((rel) => {
      const full = path.join(MEDIA_ROOT, rel), stat = fs.statSync(full);
      const parts = rel.split(path.sep), isTv = parts[0] === "TV Shows";
      return { file: rel, base: path.basename(rel), folder: path.dirname(rel),
        group: isTv ? parts.slice(0, 2).join(" / ") : (parts[1] || parts[0]),
        kind: isTv ? "TV" : parts[0] || "Media", size: stat.size, updated: stat.mtimeMs };
    });
  const prefixes = new Map();
  for (const entry of raw) {
    if (!prefixes.has(entry.folder)) prefixes.set(entry.folder, []);
    prefixes.get(entry.folder).push(entry.base);
  }
  const items = raw.map((entry) => ({ ...entry, name: displayFileName(entry.base, sharedPrefix(prefixes.get(entry.folder))),
    thumb: `/api/thumb?v=2&file=${encodeURIComponent(entry.file)}` }))
    .sort((a, b) => a.kind.localeCompare(b.kind) || a.group.localeCompare(b.group) || a.name.localeCompare(b.name));
  libraryCache = { until: Date.now() + 5 * 60_000, items };
  return items;
}

async function downloadingVideo(hash) {
  if (!/^[a-f0-9]{40}$/i.test(hash || "")) throw new Error("invalid torrent");
  const r = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(hash)}`);
  const [torrent] = r.ok ? await r.json() : [];
  if (!torrent || torrent.progress < 0.10) throw new Error("This download needs at least 10% before it can play");
  const content = path.resolve(torrent.content_path || "");
  if (!content.startsWith("/data/")) throw new Error("download path is outside the media folder");
  return { file: pickVideo(content), name: torrent.name, progress: torrent.progress };
}

const MIME = { ".mp4": "video/mp4", ".mkv": "video/x-matroska", ".webm": "video/webm", ".avi": "video/x-msvideo", ".m4v": "video/mp4" };
function serveFile(req, res, filePath) {
  const stat = fs.statSync(filePath);
  const type = MIME[path.extname(filePath).toLowerCase()] || "application/octet-stream";
  const range = req.headers.range;
  if (range) {
    const [a, b] = range.replace("bytes=", "").split("-");
    const start = Number(a) || 0;
    const end = b ? Number(b) : stat.size - 1;
    res.writeHead(206, {
      "Content-Range": `bytes ${start}-${end}/${stat.size}`, "Accept-Ranges": "bytes",
      "Content-Length": end - start + 1, "Content-Type": type,
    });
    fs.createReadStream(filePath, { start, end }).pipe(res);
  } else {
    res.writeHead(200, { "Content-Length": stat.size, "Accept-Ranges": "bytes", "Content-Type": type });
    fs.createReadStream(filePath).pipe(res);
  }
}

// ---------- watch history & resume (Stremio's Continue Watching) ----------
let watchLog = fs.existsSync(WATCH_FILE) ? JSON.parse(fs.readFileSync(WATCH_FILE, "utf8")) : {};
function saveProgress(b) {
  const key = b.type === "movie" ? b.imdbId : b.type === "file" ? `file:${b.file}` : `${b.imdbId}:${b.season}:${b.episode}`;
  watchLog[key] = { ...watchLog[key], ...b, key, updatedAt: Date.now() };
  fs.writeFileSync(WATCH_FILE, JSON.stringify(watchLog, null, 1));
  return watchLog[key];
}
function markWatched(b, watched) {
  const key = b.type === "movie" ? b.imdbId : b.type === "file" ? `file:${b.file}` : `${b.imdbId}:${b.season}:${b.episode}`;
  watchLog[key] = { ...watchLog[key], ...b, key, watched: !!watched, updatedAt: Date.now() };
  fs.writeFileSync(WATCH_FILE, JSON.stringify(watchLog, null, 1));
  return watchLog[key];
}

// ---------- subtitles (Bazarr drops .srt next to the media; serve as VTT) ----------
async function listSubs(q) {
  const file = await mediaPath(q);
  const dir = path.dirname(file);
  return fs.readdirSync(dir)
    .filter((f) => /\.(srt|vtt)$/i.test(f))
    .map((f) => ({ name: f.replace(/\.[^.]+$/, "").split(".").slice(-1)[0] || "subs",
                   url: `/api/sub?f=${encodeURIComponent(path.join(dir, f))}` }));
}
function serveSub(res, f) {
  const p = path.resolve(f);
  if (!p.startsWith("/data/") || !/\.(srt|vtt)$/i.test(p)) throw new Error("bad subtitle path");
  let text = fs.readFileSync(p, "utf8");
  if (p.toLowerCase().endsWith(".srt"))
    text = "WEBVTT\n\n" + text.replace(/\r/g, "").replace(/(\d{2}:\d{2}:\d{2}),(\d{3})/g, "$1.$2");
  res.writeHead(200, { "Content-Type": "text/vtt; charset=utf-8" });
  res.end(text);
}

// ---------- http ----------
const json = (res, code, data) => { res.writeHead(code, { "Content-Type": "application/json" }); res.end(JSON.stringify(data)); };
const readBody = (req) => new Promise((ok) => { let b = ""; req.on("data", (c) => (b += c)); req.on("end", () => ok(b ? JSON.parse(b) : {})); });
// The browser imports Zustand directly from the installed package. Keep this
// allow-list instead of exposing node_modules as a static directory.
const clientModule = (res, pathname) => {
  if (pathname !== "/vendor/zustand.js") return false;
  res.writeHead(200, { "Content-Type": "text/javascript; charset=utf-8", "Cache-Control": "public, max-age=86400" });
  res.end(fs.readFileSync(path.join(__dirname, "node_modules/zustand/esm/vanilla.mjs")));
  return true;
};

http.createServer(async (req, res) => {
  const u = new URL(req.url, "http://x");
  const q = Object.fromEntries(u.searchParams);
  try {
    if (clientModule(res, u.pathname)) return;
    if (u.pathname === "/") {
      res.writeHead(200, { "Content-Type": "text/html" });
      return res.end(fs.readFileSync(path.join(__dirname, "index.html")));
    }
    if (u.pathname === "/api/rows") return json(res, 200, rowsCache || (await loadRows()));
    if (u.pathname === "/api/catalog")
      return json(res, 200, await fetchCatalog(q.addon, q.type, q.id, { genre: q.genre, skip: q.skip, search: q.search }));
    if (u.pathname === "/api/meta") return json(res, 200, await fetchFullMeta(q.addon, q.type, q.id));
    if (u.pathname === "/api/state") return json(res, 200, await state());
    if (u.pathname === "/api/series-state") return json(res, 200, await seriesState(q.imdbId));
    if (u.pathname === "/api/stream") return serveFile(req, res, await mediaPath(q));
    if (u.pathname === "/api/library") return json(res, 200, library());
    if (u.pathname === "/api/thumb") {
      const file = libraryPath(q.file).replace(/^\/data\//, "/home/ard/");
      const r = await fetch(`${PLAYER_AGENT}/thumbnail?path=${encodeURIComponent(file)}`).catch(() => null);
      if (!r?.ok) throw new Error("thumbnail is not ready yet");
      res.writeHead(200, { "Content-Type": "image/jpeg", "Cache-Control": "public, max-age=31536000, immutable" });
      return res.end(Buffer.from(await r.arrayBuffer()));
    }
    if (u.pathname === "/api/play" && req.method === "POST") {
      // launch the file on the LAPTOP (host play-agent → VLC/mpv fullscreen on the TV),
      // seeked to the saved resume position
      const b = await readBody(req);
      const file = await mediaPath(b);
      const key = b.type === "movie" ? b.imdbId : b.type === "file" ? `file:${b.file}` : `${b.imdbId}:${b.season}:${b.episode}`;
      const e = watchLog[key];
      const resumable = e && e.position > 30 && (!e.duration || e.position < e.duration * 0.95);
      const start = resumable ? Math.max(Math.floor(e.position) - 5, 0) : 0;
      const r = await fetch(PLAYER_AGENT + "/play", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: file, start, item: b }),
      }).catch(() => null);
      const d = r && await r.json().catch(() => null);
      if (!d?.ok) throw new Error(d?.error || "play-agent not reachable on the laptop");
      return json(res, 200, { ok: true, start, player: d.player });
    }
    if (u.pathname === "/api/player") {
      // The agent owns the desktop player; expose its live state and controls as
      // a deliberately tiny proxy so the browser never needs host access.
      const action = q.action;
      const value = action === "add" ? libraryPath(q.file).replace(/^\/data\//, "/home/ard/") : q.value;
      const r = await fetch(PLAYER_AGENT + (q.playlist ? "/playlist" : q.subtitles ? "/subtitles" : action ? `/control?action=${encodeURIComponent(action)}${value ? `&value=${encodeURIComponent(value)}` : ""}` : "/"), {
        method: action ? "POST" : "GET",
      }).catch(() => null);
      const d = r && await r.json().catch(() => null);
      if (!d) throw new Error("play-agent not reachable on the laptop");
      return json(res, r.ok ? 200 : r.status, d);
    }
    if (u.pathname === "/api/redshift" && req.method === "POST") {
      const r = await fetch(PLAYER_AGENT + "/redshift-off", { method: "POST", body: "{}" }).catch(() => null);
      const d = r && await r.json().catch(() => null);
      if (!d) throw new Error("play-agent not reachable on the laptop");
      return json(res, 200, d);
    }
    if (u.pathname === "/api/watch")
      return json(res, 200, Object.values(watchLog).sort((a, b) => b.updatedAt - a.updatedAt));
    if (u.pathname === "/api/progress" && req.method === "POST")
      return json(res, 200, saveProgress(await readBody(req)));
    if (u.pathname === "/api/watch-mark" && req.method === "POST") {
      const b = await readBody(req);
      return json(res, 200, markWatched(b, b.watched !== false));
    }
    if (u.pathname === "/api/subs") return json(res, 200, await listSubs(q));
    if (u.pathname === "/api/downloads") {
      // EVERYTHING in qBittorrent — full visibility, active stuff first
      const r = await qbit("/api/v2/torrents/info?filter=all");
      const list = r.ok ? await r.json() : [];
      const active = (t) => t.state.includes("DL") || t.state === "downloading" || t.state === "metaDL";
      list.sort((a, b) => active(b) - active(a) || (a.progress === 1) - (b.progress === 1) || b.added_on - a.added_on);
      return json(res, 200, list.map((t) => ({
        hash: t.hash, name: t.name, progress: t.progress, dlspeed: t.dlspeed, upspeed: t.upspeed,
        eta: t.eta, size: t.size, state: t.state, ratio: Math.round(t.ratio * 100) / 100,
        seeds: t.num_seeds, seedsTotal: t.num_complete, peers: t.num_leechs, peersTotal: t.num_incomplete,
        playable: t.progress >= .10 && !!t.content_path,
      })));
    }
    if (u.pathname === "/api/play-download" && req.method === "POST") {
      const { hash } = await readBody(req);
      const d = await downloadingVideo(hash);
      const r = await fetch(PLAYER_AGENT + "/play", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: d.file, start: 0, item: { type: "file", file: `download:${hash}`, name: d.name } }),
      }).catch(() => null);
      const result = r && await r.json().catch(() => null);
      if (!result?.ok) throw new Error(result?.error || "play-agent not reachable on the laptop");
      return json(res, 200, { ok: true, player: result.player });
    }
    if (u.pathname === "/api/space") {
      const s = fs.statfsSync("/data/Media");
      return json(res, 200, { free: s.bavail * s.bsize, total: s.blocks * s.bsize });
    }
    if (u.pathname === "/api/delete-file" && req.method === "POST") {
      // delete an already-watched file from the library (entry stays for re-download later)
      const { type, imdbId, season, episode } = await readBody(req);
      if (type === "movie") {
        const m = await findMovie(imdbId);
        if (!m?.movieFile) throw new Error("no file to delete");
        await arr(RADARR, `/api/v3/moviefile/${m.movieFile.id}`, "DELETE");
      } else {
        const s = await findSeries(imdbId);
        if (!s) throw new Error("series not in library");
        const eps = await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`);
        const ep = eps.find((e) => e.seasonNumber === +season && e.episodeNumber === +episode);
        if (!ep?.episodeFileId) throw new Error("no file to delete");
        await arr(SONARR, `/api/v3/episodefile/${ep.episodeFileId}`, "DELETE");
      }
      return json(res, 200, { ok: true });
    }
    if (u.pathname === "/api/torrent" && req.method === "POST") {
      // pause / resume / delete(+files) — full control over qBittorrent from the UI
      const { hash, action } = await readBody(req);
      if (action === "delete") {
        await qbit("/api/v2/torrents/delete", { hashes: hash, deleteFiles: "true" });
      } else {
        // qBittorrent 5.x renamed pause/resume → stop/start; try new name, fall back
        const names = action === "pause" ? ["stop", "pause"] : ["start", "resume"];
        for (const n of names) if ((await qbit(`/api/v2/torrents/${n}`, { hashes: hash })).ok) break;
      }
      return json(res, 200, { ok: true });
    }
    if (u.pathname === "/api/sub") return serveSub(res, q.f);
    if (u.pathname === "/api/sources") return json(res, 200, await sources(q));
    if (u.pathname === "/api/grab" && req.method === "POST") {
      const { type, guid, indexerId, torrentioHash, torrentioFileIdx, imdbId, season, episode, name, poster } = await readBody(req);
      if (torrentioHash) await grabTorrentio(torrentioHash, torrentioFileIdx, { type, imdbId, season, episode, name, poster });
      else await grab(type, guid, indexerId);
      kickSequentialEnforcement();
      return json(res, 200, { ok: true });
    }
    if (u.pathname === "/api/addons" && req.method === "POST") {
      const { url } = await readBody(req);
      const manifest = await (await fetch(url)).json();
      if (!manifest.id || !manifest.catalogs) throw new Error("not a valid addon manifest");
      if (!addonUrls.includes(url)) {
        addonUrls.push(url);
        fs.writeFileSync(ADDONS_FILE, JSON.stringify(addonUrls, null, 2));
      }
      await loadRows();
      return json(res, 200, { ok: true, name: manifest.name, rows: rowsCache.length });
    }
    json(res, 404, { error: "not found" });
  } catch (e) {
    json(res, 500, { error: e.message });
  }
}).listen(PORT, () => console.log(`catalog bridge on :${PORT}`));
