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
const PROWLARR = { url: process.env.PROWLARR_URL || "http://localhost:9696", key: process.env.PROWLARR_API_KEY };
const QUALITY_PROFILE = process.env.QUALITY_PROFILE || "HD - 720p/1080p"; // by name, falls back to first
const PLAYER_AGENT = process.env.PLAYER_AGENT_URL || "http://host.docker.internal:7677";
const ADDONS_FILE = path.join(__dirname, "addons.json");
const WATCH_FILE = path.join(__dirname, "watch.json"); // resume positions + history
const DIRECT_FILE = path.join(__dirname, "direct-downloads.json"); // Torrentio → title association
const RATINGS_FILE = path.join(__dirname, "ratings.json"); // durable IMDb metadata cache
const LIBRARY_MATCHES_FILE = path.join(__dirname, "library-matches.json");
const WATCH_LOG_FILE = path.join(__dirname, "watch-log.json"); // append-only viewing sessions
const MEDIA_ROOT = "/data/Media";
let ratingCache = (() => { try { return JSON.parse(fs.readFileSync(RATINGS_FILE, "utf8")); } catch { return {}; } })();
let libraryMatches = (() => { try { return JSON.parse(fs.readFileSync(LIBRARY_MATCHES_FILE, "utf8")); } catch { return {}; } })();
const RATING_TTL = 30 * 24 * 60 * 60_000;
let rpcSequence = 0;

function persistRatings() { fs.writeFileSync(RATINGS_FILE, JSON.stringify(ratingCache, null, 1)); }
function persistLibraryMatches() { fs.writeFileSync(LIBRARY_MATCHES_FILE, JSON.stringify(libraryMatches, null, 1)); }

// Pages opened on the TV, most recent first — the phone is a poor place to
// retype a URL, so the ones you actually use become one tap.
const WEB_FILE = path.join(__dirname, "web-history.json");
let webHistory = (() => {
  try { return fs.existsSync(WEB_FILE) ? JSON.parse(fs.readFileSync(WEB_FILE, "utf8")) : []; }
  catch { return []; }
})();
function rememberWebPage(url, title) {
  webHistory = [{ url, title: title || "", at: Date.now() },
                ...webHistory.filter((entry) => entry.url !== url)].slice(0, 24);
  try { fs.writeFileSync(WEB_FILE, JSON.stringify(webHistory, null, 1)); } catch {}
}

async function agentRpc(method, params = {}) {
  const id = `catalog-${Date.now()}-${++rpcSequence}`;
  const response = await fetch(`${PLAYER_AGENT}/rpc`, {
    method: "POST", headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
    body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
  });
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) throw new Error("play-agent not reachable on the laptop");
  if (body.error) throw new Error(body.error.message || "play-agent request failed");
  return body.result;
}

function directDownloads() {
  try { return fs.existsSync(DIRECT_FILE) ? JSON.parse(fs.readFileSync(DIRECT_FILE, "utf8")) : {}; }
  catch (e) { console.error("direct download state:", e.message); return {}; }
}
// Kept in code deliberately: Torrentio is a stream-only addon, so putting its
// manifest in addons.json alone cannot make it appear in catalog shelves.
const TORRENTIO = "https://torrentio.strem.fun/qualityfilter=unknown,cam,scr,other,480p,4k,threed,dolbyvisionwithhdr,brremux,hdrall,dolbyvision";

// ---------- arr helpers ----------
async function arr(svc, p, method = "GET", body) {
  // Grabs go through here; without a deadline a stalled Radarr/Sonarr leaves
  // the UI stuck mid-action with nothing to act on.
  const res = await fetch(svc.url + p, {
    method,
    headers: { "X-Api-Key": svc.key, "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(45_000),
  });
  const text = await res.text();
  const json = text ? JSON.parse(text) : null;
  if (!res.ok) throw new Error(`${method} ${p} → ${res.status}: ${JSON.stringify(json)?.slice(0, 300)}`);
  return json;
}

async function prowlarrSearch(query) {
  if (!PROWLARR.key) throw new Error("Prowlarr is not configured");
  const res = await fetch(`${PROWLARR.url}/api/v1/search?query=${encodeURIComponent(query)}`, {
    headers: { "X-Api-Key": PROWLARR.key },
  });
  const body = await res.json();
  if (!res.ok) throw new Error(`Prowlarr search → ${res.status}`);
  return body;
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
  const cachedRating = imdbId && ratingCache[imdbId]?.value;
  return {
    imdbId, type: m.type, name: m.name, poster: m.poster,
    year: m.releaseInfo || m.year || "", rating: m.imdbRating || cachedRating || "",
    description: m.description || "", genres: m.genres || m.genre || [],
  };
}

async function imdbRating(imdbId, type) {
  if (!/^tt\d+$/.test(imdbId || "")) return null;
  const saved = ratingCache[imdbId];
  if (saved && Date.now() - saved.updatedAt < RATING_TTL) return saved.value || null;
  return cached(`rating:${imdbId}`, 24 * 60 * 60_000, async () => {
    try {
      // Cinemeta is already the catalog source. This makes one small no-key
      // request only for a visible card that omitted its score, then persists it
      // for 30 days—never a per-page fan-out on later visits.
      const d = await (await fetch(`https://v3-cinemeta.strem.io/meta/${type === "series" ? "series" : "movie"}/${imdbId}.json`)).json();
      const value = d?.meta?.imdbRating ? String(d.meta.imdbRating) : null;
      ratingCache[imdbId] = { value, updatedAt: Date.now() }; persistRatings();
      return value;
    } catch {
      ratingCache[imdbId] = { value: null, updatedAt: Date.now() }; persistRatings();
      return null;
    }
  });
}

const normalizeTitle = (value) => String(value || "").toLowerCase().replace(/\([^)]*\)/g, "").replace(/[^a-z0-9]+/g, " ").trim();
async function resolveLibraryMatch(file) {
  const items = await library();
  const item = items.find((x) => x.file === file);
  if (!item) throw new Error("library file not found");
  if (item.imdbId) return { imdbId: item.imdbId, type: item.type, rating: item.rating || await imdbRating(item.imdbId, item.type) };
  const stamp = `${item.updated}:${item.size}`;
  const saved = libraryMatches[file];
  if (saved?.stamp === stamp && Date.now() - saved.updatedAt < RATING_TTL) return saved.value;
  const type = item.kind === "TV" ? "series" : "movie";
  const query = item.group.replace(/\s*\(\d{4}\)\s*$/, "").trim();
  let value = null;
  try {
    const candidates = await fetchCatalog("https://v3-cinemeta.strem.io", type, "top", { search: query });
    const target = normalizeTitle(query);
    const best = candidates.map((candidate) => ({ candidate, name: normalizeTitle(candidate.name) }))
      .sort((a, b) => (b.name === target) - (a.name === target) || Math.abs(a.name.length - target.length) - Math.abs(b.name.length - target.length))[0]?.candidate;
    if (best?.imdbId) value = { imdbId: best.imdbId, type, rating: best.rating || await imdbRating(best.imdbId, type) };
  } catch {}
  libraryMatches[file] = { stamp, value, updatedAt: Date.now() }; persistLibraryMatches();
  return value;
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
  const direct = directDownloads();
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
  const [eps, queue, qbitInfo] = await Promise.all([
    arr(SONARR, `/api/v3/episode?seriesId=${s.id}`),
    arr(SONARR, "/api/v3/queue?pageSize=500"),
    qbit("/api/v2/torrents/info?filter=all"),
  ]);
  const torrents = qbitInfo.ok ? await qbitInfo.json() : [];
  const torrentByHash = new Map(torrents.map((t) => [String(t.hash || "").toLowerCase(), t]));
  const dl = new Map();
  for (const r of queue.records || [])
    if (r.episodeId) {
      const hash = String(r.downloadId || "").toLowerCase();
      const torrent = torrentByHash.get(hash);
      dl.set(r.episodeId, { progress: torrent?.progress ?? (r.size ? 1 - r.sizeleft / r.size : 0), hash, torrent });
    }
  // Sonarr knows which episode a queue item belongs to; qBittorrent knows the
  // accurate total and contiguous first-piece progress. Join the two here so
  // an episode badge is never less accurate than the Downloads drawer.
  const bufferByHash = new Map();
  await Promise.all([...new Set([...dl.values()].map((x) => x.hash).filter(Boolean))].map(async (hash) => {
    const torrent = torrentByHash.get(hash);
    if (!torrent) return;
    try { bufferByHash.set(hash, await contiguousStart(torrent)); } catch {}
  }));
  const episodes = {};
  for (const e of eps) {
    const key = `${e.seasonNumber}x${e.episodeNumber}`;
    const download = dl.get(e.id);
    const buffer = download && bufferByHash.get(download.hash);
    const base = download
      ? { status: "downloading", progress: download.progress, torrentHash: download.hash || undefined,
          buffered: buffer?.ratio ?? 0, playable: !!buffer?.playable }
      : e.hasFile ? { status: "library" }
      : e.monitored ? { status: "wanted" }
      : { status: "none" };
    // Sonarr's TVDB metadata is fresher than Cinemeta's cache (episode titles/air
    // dates often still "TBA" there) — pass it along so the UI can prefer it.
    episodes[key] = { ...base, title: e.title || "", air: (e.airDateUtc || "").slice(0, 10) };
  }
  // Torrentio downloads intentionally bypass Sonarr.  Keep their exact
  // episode-level state here too; otherwise a successful source click looks
  // like it did nothing until the torrent has finished and been imported.
  const direct = directDownloads();
  for (const [hash, d] of Object.entries(direct)) {
    if (d.type !== "series" || d.imdbId !== imdbId || d.season == null || d.episode == null) continue;
    const torrent = torrents.find((t) => t.hash === hash);
    const key = `${d.season}x${d.episode}`;
    // Never replace a real Sonarr library file with an older duplicate torrent.
    if (!torrent || episodes[key]?.status === "library") continue;
    let buffer = { playable: false, ratio: 0 };
    try { buffer = await contiguousStart(torrent); } catch {}
    episodes[key] = {
      ...episodes[key], status: torrent.progress >= 1 ? "library" : "downloading",
      progress: torrent.progress, torrentHash: hash, direct: true,
      playable: torrent.progress >= 1 || buffer.playable, buffered: buffer.ratio,
    };
  }
  // A direct season pack has no Sonarr queue records. Map its selected torrent
  // files back to episode numbers so the season page can expose the same
  // progress / continuous-buffer truth that the Downloads drawer exposes.
  for (const [hash, d] of Object.entries(direct)) {
    if (d.type !== "seasonPack" || d.imdbId !== imdbId || d.season == null) continue;
    const torrent = torrentByHash.get(String(hash).toLowerCase());
    if (!torrent) continue;
    try {
      const filesResponse = await qbit(`/api/v2/torrents/files?hash=${encodeURIComponent(hash)}`);
      if (!filesResponse.ok) continue;
      const files = await filesResponse.json();
      const pieces = torrent.progress >= 1 ? null : await pieceStates(torrent);
      for (const file of files) {
        if (+file.priority === 0) continue; // explicitly excluded by the user
        const episode = episodeInFile(file.name, d.season);
        if (!episode) continue;
        const key = `${d.season}x${episode}`;
        if (episodes[key]?.status === "library") continue;
        const range = Array.isArray(file.piece_range) ? file.piece_range : null;
        const buffer = file.progress >= 1 ? { bytes:file.size, ratio:1, playable:true }
          : range && pieces ? contiguousPieceRange(torrent, pieces, range[0], range[1], file.size)
          : { bytes:0, ratio:0, playable:false };
        episodes[key] = { ...episodes[key], status:file.progress >= 1 ? "library" : "downloading",
          progress:file.progress, torrentHash:hash, fileIndex:file.index, direct:true,
          playable:buffer.playable, buffered:buffer.ratio };
      }
    } catch (e) { console.error("season-pack state:", e.message); }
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
const mapProwlarrRelease = (r) => ({
  guid: r.guid, indexerId: r.indexerId, indexer: r.indexer, title: r.title,
  infoHash: r.infoHash || "", quality: "Season pack", size: r.size,
  seeders: r.seeders ?? null, leechers: r.leechers ?? null, age: r.age,
  rejected: false, rejections: [], seasonPack: true,
});
// Seeder count is important, but it should not make a low-quality foreign dub
// look like the best choice merely because it is popular. Prefer a reasonable
// English-compatible WEB release at the configured viewing quality, then use
// seeders as the decisive tie-breaker.
function releaseScore(r) {
  const title = String(r.title || "").toLowerCase();
  let score = Math.log10((r.seeders || 0) + 1) * 18;
  if (/\b(1080p|1080i)\b/.test(title)) score += 42;
  else if (/\b720p\b/.test(title)) score += 28;
  else if (/\b(2160p|4k)\b/.test(title)) score += 18;
  else if (/\b480p\b/.test(title)) score -= 18;
  if (/\b(web[ .-]?(dl|rip)|amzn|nf|dsnp|hmax|atvp)\b/.test(title)) score += 9;
  if (/\b(remux|bluray|bdrip)\b/.test(title)) score += 3;
  if (/\b(eng|english|multi|original)\b/.test(title)) score += 7;
  // These labels do not prove a release is unwatchable, but an unlabeled or
  // explicitly English release is the useful default for this English setup.
  if (/\b(rus|russian|ukr|ukrainian|ita|italian|vostfr|french|german|deutsch|spanish|espanol|nordic|hindi|tam|telugu|dubbed)\b/.test(title)) score -= 36;
  if (/\b(?:cam|telesync|hdts|scr)/.test(title)) score -= 80;
  return score;
}
const byPreference = (a, b) => releaseScore(b) - releaseScore(a) || (b.seeders || 0) - (a.seeders || 0) || (a.size || 0) - (b.size || 0);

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
  if (q.type === "series" && q.scope === "season") return seasonPackSources(q);
  if (q.provider === "torrentio") return { releases: await torrentioSources(q), cached: false };
  const key = `sources:${q.type}:${q.imdbId}:${q.season || ""}:${q.episode || ""}`;
  // Availability changes rapidly. Catalogs can stay cached for many minutes,
  // but a source list must be fresh enough that its first result is meaningful.
  return cached(key, 2 * 60_000, async () => {
  const torrentio = torrentioSources(q).catch((e) => { console.error("torrentio:", e.message); return []; });
  if (q.type === "movie") {
    const m = await ensureMovie(q.imdbId);
    const rel = await arr(RADARR, `/api/v3/release?movieId=${m.id}`);
    return { releases: [...dedupeReleases(rel.map(mapRelease)), ...(await torrentio)].sort(byPreference), cached: false };
  }
  const s = await ensureSeries(q.imdbId);
  const eps = await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`);
  const ep = eps.find((e) => e.seasonNumber === +q.season && e.episodeNumber === +q.episode);
  if (!ep) throw new Error(`S${q.season}E${q.episode} not in Sonarr yet — try again in a moment`);
  const rel = await arr(SONARR, `/api/v3/release?episodeId=${ep.id}`);
  return { releases: [...dedupeReleases(rel.map(mapRelease)), ...(await torrentio)].sort(byPreference), cached: false };
  });
}

async function seasonPackSources(q) {
  const season = +q.season;
  if (!Number.isInteger(season) || season < 0) throw new Error("a season is required");
  const series = await ensureSeries(q.imdbId);
  const tag = `S${String(season).padStart(2, "0")}`;
  const titleWords = series.title.toLowerCase().split(/[^a-z0-9]+/).filter((x) => x.length > 2);
  const releases = await cached(`season-packs:${q.imdbId}:${season}`, 2 * 60_000, async () => {
    const result = await prowlarrSearch(`${series.title} ${tag}`);
    return result.filter((r) => {
      const name = String(r.title || "").toLowerCase();
      const seasonMatch = new RegExp(`\\bs0?${season}(?!e\\d)|\\bseason[ ._-]*0?${season}\\b`, "i").test(name);
      const episodeMatch = new RegExp(`\\bs0?${season}e\\d{1,3}\\b`, "i").test(name);
      return seasonMatch && !episodeMatch && titleWords.every((word) => name.includes(word));
    }).map(mapProwlarrRelease);
  });
  return { releases: dedupeReleases(releases).sort(byPreference), cached: false, seasonPack: true };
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

// qBittorrent answers a magnet it already holds with 409 Conflict.  That is not
// a failure: the pack you grabbed episode 21 from is exactly the one episode 22
// lives in, so adopt the existing torrent and let the caller choose files.
async function addTorrent(urls, savepath) {
  const added = await qbit("/api/v2/torrents/add", { urls, savepath, autoTMM: "false" });
  if (added.ok) return { adopted: false };
  if (added.status === 409) return { adopted: true };
  throw new Error(`qBittorrent add failed (${added.status})`);
}

// Grab exactly one user-chosen release; the arr sends it to qBittorrent and imports it.
async function grab(type, guid, indexerId) {
  const svc = type === "movie" ? RADARR : SONARR;
  const result = await arr(svc, "/api/v3/release", "POST", { guid, indexerId });
  kickSequentialEnforcement(); // Arr hands the torrent to qBittorrent asynchronously
  return result;
}

async function grabSeasonPack(guid, indexerId, association = {}) {
  // Prowlarr returns direct magnets for many public indexers.  Adding those
  // directly keeps a complete season together instead of asking Sonarr to
  // infer a single episode from a multi-file release.  Other indexers retain
  // Sonarr's established grab path as a fallback.
  const hash = typeof guid === "string" && (guid.match(/[?&]xt=urn:btih:([a-f0-9]{40})/i)?.[1] || "").toLowerCase();
  if (!hash) return grab("series", guid, indexerId);
  const savepath = `/data/Media/Season Packs/${hash}`;
  const { adopted } = await addTorrent(guid, savepath);
  const direct = directDownloads();
  direct[hash] = { ...direct[hash], ...association, type: "seasonPack", hash, addedAt: direct[hash]?.addedAt || Date.now() };
  fs.writeFileSync(DIRECT_FILE, JSON.stringify(direct, null, 2));
  await makeSequential(hash);
  return { hash, adopted, pack: true };
}

async function grabTorrentio(infoHash, fileIdx, association = {}) {
  if (!/^[a-f0-9]{40}$/i.test(infoHash) || !Number.isInteger(+fileIdx) || +fileIdx < 0)
    throw new Error("invalid Torrentio source");
  // A stable per-torrent folder makes these direct downloads visible in Library
  // without involving Sonarr/Radarr's import rules.
  const savepath = `/data/Media/Torrentio/${infoHash.toLowerCase()}`;
  const { adopted } = await addTorrent(`magnet:?xt=urn:btih:${infoHash}`, savepath);
  const hash = infoHash.toLowerCase();
  const direct = directDownloads();
  direct[hash] = { ...direct[hash], ...association, hash, addedAt: direct[hash]?.addedAt || Date.now() };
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
        // Never switch off a file the user already asked for in an earlier
        // grab from the same pack — only ignore the ones nobody wanted.
        const all = files.map((f, i) => ({ f, i }))
          .filter(({ f, i }) => i !== +fileIdx && (f.priority === 0 || !adopted))
          .map(({ i }) => i).join("|");
        if (all) await qbit("/api/v2/torrents/filePrio", { hash, id: all, priority: "0" });
        await qbit("/api/v2/torrents/filePrio", { hash, id: String(fileIdx), priority: "7" });
        return;
      }
    } catch {}
    if (tries) setTimeout(() => choose(tries - 1), 2500);
  };
  choose();
  return { hash, adopted };
}

// ---------- qBittorrent: force sequential download on everything ----------
// Sequential + first/last-piece priority is what makes watch-while-downloading work.
const QBIT = {
  url: process.env.QBIT_URL || "http://localhost:8081",
  user: process.env.QBIT_USER, pass: process.env.QBIT_PASS,
};
let qbitCookie = null;
async function qbit(p, params) {
  // A restarting qBittorrent used to leave these requests hanging forever, and
  // with them the browser's "Adding…" state. Fail fast with a real message.
  const doReq = () => fetch(QBIT.url + p, {
    method: params ? "POST" : "GET",
    headers: { Cookie: qbitCookie || "", ...(params && { "Content-Type": "application/x-www-form-urlencoded" }) },
    body: params ? new URLSearchParams(params) : undefined,
    signal: AbortSignal.timeout(8000),
  });
  let res = await doReq();
  if (res.status === 403 || res.status === 401) {
    const login = await fetch(QBIT.url + "/api/v2/auth/login", {
      method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ username: QBIT.user, password: QBIT.pass }),
      signal: AbortSignal.timeout(8000),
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
      json: JSON.stringify({ add_trackers_enabled: true, add_trackers: trackerList, enable_piece_extent_affinity: true }),
    });
    console.log(`trackers refreshed: ${trackerList.split("\n").filter(Boolean).length} in list`);
  } catch (e) { console.error("trackers:", e.message); }
}
setInterval(refreshTrackers, 24 * 3600 * 1000);
refreshTrackers();

const trackersInjected = new Set();
const sequentialLocks = new Map();
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// qBittorrent exposes these as *toggles*, not "set true" endpoints.  Never
// let two periodic checks toggle the same setting concurrently: false → true
// → false is exactly the race that makes a torrent look non-sequential.
async function ensureSequential(hash) {
  if (!/^[a-f0-9]{40}$/i.test(hash || "")) return false;
  for (let attempt = 0; attempt < 3; attempt++) {
    const r = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(hash)}`);
    const [t] = r.ok ? await r.json() : [];
    if (!t) return false; // Arr/qBittorrent has not registered the handoff yet
    if (!t.seq_dl) {
      const changed = await qbit("/api/v2/torrents/toggleSequentialDownload", { hashes: t.hash });
      if (!changed.ok) throw new Error(`could not enable sequential mode (${changed.status})`);
    }
    if (!t.f_l_piece_prio) {
      const changed = await qbit("/api/v2/torrents/toggleFirstLastPiecePrio", { hashes: t.hash });
      if (!changed.ok) throw new Error(`could not enable first/last priority (${changed.status})`);
    }
    // Verify after the mutation. qBittorrent may still be processing a just-
    // added magnet, so retry rather than assuming a 200 changed the state.
    const verify = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(hash)}`);
    const [after] = verify.ok ? await verify.json() : [];
    if (after?.seq_dl && after?.f_l_piece_prio) return true;
    await delay(180 * (attempt + 1));
  }
  return false;
}
function makeSequential(hash) {
  const prior = sequentialLocks.get(hash) || Promise.resolve();
  const work = prior.catch(() => {}).then(() => ensureSequential(hash));
  sequentialLocks.set(hash, work);
  work.finally(() => { if (sequentialLocks.get(hash) === work) sequentialLocks.delete(hash); });
  return work;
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
  // and qBittorrent's metadata phase. The per-hash lock above makes overlapping
  // passes safe, so use a dense window for every newly-created download.
  [0, 250, 750, 1500, 3000, 6000, 10000].forEach((delay) => setTimeout(enforceSequential, delay));
}
setInterval(enforceSequential, 3000);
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
  // A season pack was added directly to qBittorrent, so Sonarr has no queue
  // row for its individual episodes. Resolve the requested selected file
  // safely and permit playback once that file's own opening bytes are ready.
  const seasonFile = await seasonPackEpisodePath(q);
  if (seasonFile) return seasonFile;
  // A source chosen in Torrentio is tracked separately from Sonarr.  Once it
  // has enough sequentially-downloaded data, play that exact episode on TV.
  const direct = directDownloads();
  const record = Object.entries(direct).find(([, d]) => d.type === "series" && d.imdbId === q.imdbId
    && +d.season === +q.season && +d.episode === +q.episode);
  if (record) return (await downloadingVideo(record[0])).file;
  throw new Error("episode has no file yet");
}

function episodeInFile(name, season) {
  const hit = String(name || "").match(new RegExp(`(?:\\bS0?${+season}E(\\d{1,3})\\b|\\b${+season}x(\\d{1,3})\\b)`, "i"));
  return +(hit?.[1] || hit?.[2] || 0);
}
async function seasonPackEpisodePath(q) {
  const direct = directDownloads();
  const entry = Object.entries(direct).find(([, d]) => d.type === "seasonPack" && d.imdbId === q.imdbId && +d.season === +q.season);
  if (!entry) return null;
  const [hash] = entry;
  const response = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(hash)}`);
  const [torrent] = response.ok ? await response.json() : [];
  if (!torrent) return null;
  const filesResponse = await qbit(`/api/v2/torrents/files?hash=${encodeURIComponent(hash)}`);
  if (!filesResponse.ok) return null;
  const file = (await filesResponse.json()).find((f) => +f.priority !== 0 && episodeInFile(f.name, q.season) === +q.episode);
  if (!file) return null;
  let buffer = { playable:file.progress >= 1, ratio:file.progress >= 1 ? 1 : 0 };
  if (!buffer.playable && Array.isArray(file.piece_range)) {
    try { buffer = contiguousPieceRange(torrent, await pieceStates(torrent), file.piece_range[0], file.piece_range[1], file.size); } catch {}
  }
  if (!buffer.playable) throw new Error(`Waiting for this episode's continuous first 5% (currently ${(buffer.ratio * 100).toFixed(1)}%)`);
  const root = path.resolve(torrent.content_path || "");
  const selected = path.resolve(root, file.name);
  if (!selected.startsWith(MEDIA_ROOT + path.sep) || !fs.existsSync(selected)) throw new Error("season-pack episode file is not available yet");
  return selected;
}

// Start a series with every locally-available following episode queued.  The
// first element is always the selected file; missing/downloading episodes are
// deliberately skipped so VLC never stops the queue on an unavailable item.
async function seriesPlaylist(q, selectedPath) {
  if (q.type !== "series") return [];
  const s = await findSeries(q.imdbId);
  if (!s) return [];
  const eps = await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`);
  const after = (e) => e.seasonNumber > +q.season || (e.seasonNumber === +q.season && e.episodeNumber > +q.episode);
  const following = eps.filter((e) => e.hasFile && after(e))
    .sort((a, b) => a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber);
  const common = { type: "series", imdbId: q.imdbId, seriesName: q.seriesName, poster: q.poster };
  const items = [{ path: selectedPath, item: { ...common, season: +q.season, episode: +q.episode, name: q.name } }];
  for (const ep of following) {
    try {
      const file = await arr(SONARR, `/api/v3/episodefile/${ep.episodeFileId}`);
      if (file?.path) items.push({ path: file.path, item: { ...common, season: ep.seasonNumber, episode: ep.episodeNumber,
        name: `${q.seriesName || s.title} · S${ep.seasonNumber}E${ep.episodeNumber}` } });
    } catch {} // A file may disappear during an Arr import; leave it out of the queue.
  }
  return items;
}

// A raw library folder is often a course, an album, or a manually curated
// sequence. Starting one file should therefore carry the rest of that folder
// into VLC, just like starting an episode carries following episodes.
function libraryFolderPlaylist(q, selectedPath) {
  if (q.type !== "file") return [];
  const folder = path.dirname(selectedPath);
  if (!folder.startsWith(MEDIA_ROOT + path.sep)) return [];
  let entries;
  try {
    entries = fs.readdirSync(folder, { withFileTypes:true })
      .filter((entry) => entry.isFile() && VIDEO.test(entry.name))
      .map((entry) => path.join(folder, entry.name))
      .sort((a, b) => path.basename(a).localeCompare(path.basename(b), undefined, { numeric:true, sensitivity:"base" }));
  } catch { return []; }
  const startAt = entries.indexOf(selectedPath);
  if (startAt < 0) return [];
  return entries.slice(startAt).map((file, index) => ({
    path: file,
    item: index === 0 ? { ...q } : {
      type:"file", file:path.relative(MEDIA_ROOT, file), name:tidyName(path.basename(file)),
    },
  }));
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
let libraryIdentityCache = null;
let libraryRatingWarmup = null;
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
async function libraryIdentities() {
  if (libraryIdentityCache && libraryIdentityCache.until > Date.now()) return libraryIdentityCache.value;
  const value = { movies: new Map(), seriesRoots: [] };
  try {
    const [movies, series] = await Promise.all([arr(RADARR, "/api/v3/movie"), arr(SONARR, "/api/v3/series")]);
    for (const movie of movies) if (movie.movieFile?.path && movie.imdbId)
      value.movies.set(path.normalize(movie.movieFile.path), { imdbId: movie.imdbId, type: "movie", rating: ratingCache[movie.imdbId]?.value || "" });
    value.seriesRoots = series.filter((s) => s.path && s.imdbId).map((s) => ({
      root: path.normalize(s.path), imdbId: s.imdbId, type: "series", rating: ratingCache[s.imdbId]?.value || "",
    })).sort((a, b) => b.root.length - a.root.length);
  } catch (e) { console.error("library identities:", e.message); }
  libraryIdentityCache = { until: Date.now() + 5 * 60_000, value };
  return value;
}
function identityFor(filePath, identities) {
  const absolute = path.normalize(filePath);
  const movie = identities.movies.get(absolute);
  if (movie) return movie;
  return identities.seriesRoots.find((series) => absolute.startsWith(series.root + path.sep)) || {};
}
async function library() {
  if (libraryCache && libraryCache.until > Date.now()) {
    void warmKnownLibraryRatings(libraryCache.items);
    return libraryCache.items;
  }
  const identities = await libraryIdentities();
  const raw = fs.readdirSync(MEDIA_ROOT, { recursive: true })
    .filter((rel) => VIDEO.test(rel))
    .map((rel) => {
      const full = path.join(MEDIA_ROOT, rel), stat = fs.statSync(full);
      const parts = rel.split(path.sep), isTv = parts[0] === "TV Shows";
      return { file: rel, base: path.basename(rel), folder: path.dirname(rel),
        group: isTv ? parts.slice(0, 2).join(" / ") : (parts[1] || parts[0]),
        kind: isTv ? "TV" : parts[0] || "Media", size: stat.size, updated: stat.mtimeMs,
        // A torrent's not-yet-downloaded files exist at full length but occupy
        // almost no blocks. That difference is the only way to tell an episode
        // that is really here from a placeholder VLC would skip in a millisecond.
        allocated: stat.blocks * 512 };
    });
  const prefixes = new Map();
  for (const entry of raw) {
    if (!prefixes.has(entry.folder)) prefixes.set(entry.folder, []);
    prefixes.get(entry.folder).push(entry.base);
  }
  const items = raw.map((entry) => ({ ...entry, ...identityFor(path.join(MEDIA_ROOT, entry.file), identities),
    name: displayFileName(entry.base, sharedPrefix(prefixes.get(entry.folder))),
    thumb: `/api/thumb?v=2&file=${encodeURIComponent(entry.file)}` }))
    // The filesystem tree is the user's intended course/season order. Do not
    // sort on the shortened card title: that interleaves "01" files from
    // unrelated subfolders. Numeric path sorting keeps 02. Awareness before
    // 03. Proof, and 3.mp4 before 10.mp4 inside each folder.
    .sort((a, b) => a.file.localeCompare(b.file, undefined, { numeric:true, sensitivity:"base" }));
  libraryCache = { until: Date.now() + 5 * 60_000, items };
  // Arr already supplies stable IMDb ids for these files. Fill their durable
  // rating cache quietly in the background (two at a time), rather than making
  // the Library route wait for a large fan-out or asking again on every visit.
  void warmKnownLibraryRatings(items);
  return items;
}

// ---------- downloaded titles (seasons and movies, treated alike) ----------
// The home rail asks one question: what is already on the disk and where did I
// leave it? A season is one card exactly like a movie is; the only difference a
// season earns is an episode count and a "partial" mark when the disk holds
// fewer episodes than the season has.
const EPISODE_CODE = /\bS(\d{1,3})[ ._-]?E(\d{1,3})\b|\b(\d{1,2})x(\d{2,3})\b/i;
const FOLDER_NOISE = new Set(["TV Shows", "Torrentio", "Movies", "Season Packs", "Media"]);
function episodeOf(base) {
  const m = base.match(EPISODE_CODE);
  if (!m) return null;
  const season = +(m[1] ?? m[3]), episode = +(m[2] ?? m[4]);
  return Number.isFinite(season) && Number.isFinite(episode) ? { season, episode, index: m.index } : null;
}
// Folder names are release names as often as they are titles. The technical
// soup after the title is noise on a 138px card.
const RELEASE_SOUP = /[ ._-](?:\d{3,4}p|WEB[ ._-]?DL|WEBRip|BluRay|BRRip|HDTV|x26[45]|h[ ._-]?26[45]|HEVC|10bits?|AAC\d?|DDP?\d|DTS|Atmos|AMZN|NF|DSNP|HMAX|REPACK|PROPER|YTS)\b/i;
function cleanTitle(value) {
  const text = String(value || "");
  const cut = text.search(RELEASE_SOUP);
  return ((cut > 0 ? text.slice(0, cut) : text).replace(/[._]+/g, " ").replace(/\s+/g, " ").trim()) || text;
}
// Release folders spell the same show three ways ("Friends", "Friends (1994)",
// "friends 1994"). Group on a normalised key so one season is one card, and
// keep the nicest spelling for the label.
const titleKey = (title, dropYear) => {
  const flat = String(title || "").toLowerCase().replace(/[^a-z0-9]+/g, "");
  return dropYear ? flat.replace(/(19|20)\d{2}$/, "") || flat : flat;
};
const niceCase = (title) => /[A-Z]/.test(title) ? title
  : title.replace(/\b[a-z]/g, (letter) => letter.toUpperCase());
function folderTitle(folder) {
  const parts = String(folder || "").split("/").filter((part) => part
    && !/^season\b/i.test(part) && !/^s\d{1,3}$/i.test(part)
    && !/^[0-9a-f]{32,40}$/i.test(part) && !FOLDER_NOISE.has(part));
  return parts[parts.length - 1] || "";
}
function showTitle(entry, code) {
  // The filename prefix in front of S03E08 is the most reliable show name we
  // have; season-pack folders often name the show only once, in the folder.
  const head = code ? tidyName(entry.base.slice(0, code.index)).replace(/[-–—·.\s]+$/, "").trim() : "";
  return head || folderTitle(entry.folder) || entry.group || "TV";
}
let seriesSeasonCache = null;
async function seriesSeasons() {
  // One Sonarr call answers "how many episodes does this season have" for every
  // managed show. Anything Sonarr does not know still gets a card — it just
  // cannot be called complete or partial with authority.
  if (seriesSeasonCache && seriesSeasonCache.until > Date.now()) return seriesSeasonCache.value;
  const value = new Map();
  try {
    for (const s of await arr(SONARR, "/api/v3/series")) {
      if (!s.imdbId) continue;
      const seasons = new Map();
      for (const season of s.seasons || []) seasons.set(+season.seasonNumber, {
        aired: +(season.statistics?.episodeCount || 0),
        total: +(season.statistics?.totalEpisodeCount || 0),
      });
      value.set(s.imdbId, { title: s.title, seasons });
    }
  } catch (e) { console.error("series seasons:", e.message); }
  seriesSeasonCache = { until: Date.now() + 5 * 60_000, value };
  return value;
}
function progressFor(entry, code) {
  // The same episode can have been played from the Library (a file key) or from
  // its series page (an imdb key). Whichever was touched last is the truth.
  const keys = [`file:${entry.file}`];
  if (entry.imdbId && code) keys.push(`${entry.imdbId}:${code.season}:${code.episode}`);
  if (entry.imdbId && entry.type === "movie") keys.push(entry.imdbId);
  return keys.map((key) => watchLog[key]).filter(Boolean)
    .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))[0] || null;
}
async function downloadedTitles() {
  const [items, series] = await Promise.all([library(), seriesSeasons()]);
  const groups = new Map();
  for (const entry of items) {
    const code = episodeOf(entry.base);
    const known = entry.imdbId ? series.get(entry.imdbId) : null;
    let id, kind, title, season = null;
    if (code) {
      kind = "season"; season = code.season;
      title = known?.title || cleanTitle(showTitle(entry, code));
      // Key on the title, never the imdb id: the same season often exists both
      // under Sonarr's series root and as a raw Torrentio pack, and two cards
      // for one season is exactly what this rail is meant to avoid.
      id = `season:${titleKey(title, true)}:${season}`;
    } else if (entry.type === "movie" || entry.kind === "Movies"
               || ["Torrentio", "Season Packs"].includes(entry.kind)) {
      // Anything a torrent dropped that is not an episode is a film; a course or
      // an album lives in its own folder tree and stays a collection.
      kind = "movie";
      title = cleanTitle(folderTitle(entry.folder) || tidyName(entry.base));
      id = `movie:${titleKey(title, false) || entry.folder}`;
    } else {
      kind = "collection";
      title = cleanTitle(folderTitle(entry.folder) || entry.group || "Files");
      id = `folder:${entry.folder}`;
    }
    if (!groups.has(id)) groups.set(id, {
      id, kind, title, season, imdbId: entry.imdbId || null, type: entry.type || null,
      folder: entry.folder, files: [], size: 0, updated: 0,
      titled: !!known,
      poster: entry.imdbId ? `https://images.metahub.space/poster/small/${entry.imdbId}/img` : "",
      thumb: entry.thumb, rating: entry.rating || "",
    });
    const group = groups.get(id);
    // Sonarr's spelling beats a release name parsed out of a filename.
    if (known && !group.titled) { group.title = known.title; group.titled = true; }
    const watch = progressFor(entry, code);
    group.files.push({
      file: entry.file, name: entry.name, base: entry.base, size: entry.size, updated: entry.updated,
      ready: !entry.size || entry.allocated == null || entry.allocated >= entry.size * 0.9,
      season: code?.season ?? null, episode: code?.episode ?? null,
      position: watch?.position || 0, duration: watch?.duration || 0,
      finished: isFinished(watch), watchedAt: watch?.updatedAt || 0,
    });
    group.size += entry.size;
    group.updated = Math.max(group.updated, entry.updated);
    if (!group.rating && entry.rating) group.rating = entry.rating;
    if (!group.poster && entry.imdbId) { group.poster = `https://images.metahub.space/poster/small/${entry.imdbId}/img`; group.imdbId = entry.imdbId; }
  }
  // A season pack that Sonarr never imported has no poster of its own, but the
  // same show under Sonarr's root does. Share it across same-titled groups.
  const artByTitle = new Map();
  for (const group of groups.values()) {
    group.title = niceCase(group.title);
    const key = titleKey(group.title, true);
    if (group.imdbId && !artByTitle.has(key)) artByTitle.set(key, group);
  }
  for (const group of groups.values()) {
    const art = !group.imdbId && group.kind === "season" ? artByTitle.get(titleKey(group.title, true)) : null;
    if (art) {
      group.imdbId = art.imdbId; group.poster = art.poster; group.rating = group.rating || art.rating;
      if (art.titled) group.title = art.title; // one show, one spelling
    }
  }
  const result = [];
  for (const group of groups.values()) {
    group.files.sort((a, b) => (a.episode ?? 0) - (b.episode ?? 0)
      || a.file.localeCompare(b.file, undefined, { numeric: true, sensitivity: "base" }));
    if (group.kind === "season") {
      // The same episode in two folders (an imported copy and the pack it came
      // from) is one episode. Keep whichever one was actually watched, then the
      // bigger file — the pack's copy is usually the one still downloading.
      const best = new Map();
      // Playable beats a placeholder, watched beats untouched, then the more
      // recent play, then the bigger file.
      const score = (f) => [f.ready ? 1 : 0, f.finished ? 1 : 0, f.watchedAt, f.size];
      const beats = (candidate, holder) => {
        const [mine, theirs] = [score(candidate), score(holder)];
        for (let i = 0; i < mine.length; i++) if (mine[i] !== theirs[i]) return mine[i] > theirs[i];
        return false;
      };
      for (const file of group.files) {
        const rival = best.get(file.episode);
        if (!rival || beats(file, rival)) best.set(file.episode, file);
      }
      group.files = [...best.values()].sort((a, b) => (a.episode ?? 0) - (b.episode ?? 0));
      group.size = group.files.reduce((sum, file) => sum + file.size, 0);
    }
    const ready = group.files.filter((f) => f.ready);
    const have = ready.length;
    group.size = ready.reduce((sum, file) => sum + file.size, 0);
    const pending = group.files.length - have;
    const finished = ready.filter((f) => f.finished).length;
    const stats = group.kind === "season" && group.imdbId
      ? series.get(group.imdbId)?.seasons.get(group.season) : null;
    // Sonarr knows the real episode count; without it, a gap in the numbering is
    // the only honest evidence that a season is incomplete.
    const highest = group.files.reduce((max, f) => Math.max(max, f.episode || 0), 0);
    const total = group.kind !== "season" ? have
      : Math.max(have, stats?.aired || 0, highest);
    const partial = group.kind === "season" && have < total;
    const fractional = ready.reduce((sum, f) =>
      sum + (f.finished ? 1 : f.duration ? Math.min(f.position / f.duration, 1) : 0), 0);
    const lastWatchedAt = group.files.reduce((max, f) => Math.max(max, f.watchedAt), 0);
    // Resume means the first episode that is not done — the one VLC would put on
    // next — with its own saved position when it was interrupted mid-way.
    const next = ready.find((f) => !f.finished) || null;
    // Nothing playable means it is a download, not a downloaded title; the
    // Downloads drawer is where those belong.
    if (!have) continue;
    result.push({
      ...group,
      files: ready, have, total, partial, pending, finishedCount: finished,
      allEpisodes: stats?.total || null,
      progress: have ? fractional / have : 0,
      lastWatchedAt, done: have > 0 && finished === have,
      next: next && {
        file: next.file, name: next.name, season: next.season, episode: next.episode,
        position: next.position, duration: next.duration,
        // Playing by file path always works; a season pack that Sonarr never
        // imported is exactly the case a series identity would fail on.
        item: { type: "file", file: next.file, name: next.name },
      },
    });
  }
  // Untouched things stay browsable, half-watched things stay reachable, and
  // what you have finished sinks to the bottom instead of being deleted.
  const rank = (g) => g.done ? 2 : g.lastWatchedAt ? 0 : 1;
  return result.sort((a, b) => rank(a) - rank(b)
    || (rank(a) === 1 ? b.updated - a.updated : b.lastWatchedAt - a.lastWatchedAt)
    || a.title.localeCompare(b.title));
}

function needsRating(imdbId) {
  const saved = ratingCache[imdbId];
  return !saved || Date.now() - saved.updatedAt >= RATING_TTL;
}
function warmKnownLibraryRatings(items) {
  if (libraryRatingWarmup) return libraryRatingWarmup;
  const byId = new Map();
  for (const item of items) if (item.imdbId && needsRating(item.imdbId)) byId.set(item.imdbId, item.type || "movie");
  const jobs = [...byId];
  if (!jobs.length) return Promise.resolve();
  let next = 0;
  libraryRatingWarmup = Promise.all(Array.from({ length: Math.min(2, jobs.length) }, async () => {
    while (next < jobs.length) {
      const [imdbId, type] = jobs[next++];
      const rating = await imdbRating(imdbId, type);
      // The in-memory five-minute library cache is updated too, so the next
      // navigation already has the score without rebuilding the whole library.
      for (const item of items) if (item.imdbId === imdbId) item.rating = rating || "";
    }
  })).catch((e) => console.error("library rating warmup:", e.message)).finally(() => { libraryRatingWarmup = null; });
  return libraryRatingWarmup;
}

// A VLC process can outlive a play-agent restart. Recover its stable watch key
// from the media path rather than losing progress just because its launcher did.
const externalPathIdentity = new Map();
async function identityFromHostPath(hostPath) {
  if (typeof hostPath !== "string") return null;
  const mediaPath = path.normalize(hostPath.replace(/^\/home\/ard\/Media\//, "/data/Media/"));
  if (!mediaPath.startsWith(MEDIA_ROOT + path.sep)) return null;
  const hit = externalPathIdentity.get(mediaPath);
  if (hit && hit.until > Date.now()) return hit.value;
  let value = null;
  const torrentMatch = mediaPath.match(/^\/data\/Media\/Torrentio\/([a-f0-9]{40})\//i);
  const direct = torrentMatch && directDownloads()[torrentMatch[1]];
  if (direct?.type && direct.imdbId) value = { ...direct };
  else {
    const identities = await libraryIdentities();
    const base = identityFor(mediaPath, identities);
    if (base.imdbId && base.type === "movie") value = { type:"movie", imdbId:base.imdbId };
    if (base.imdbId && base.type === "series") {
      const ep = path.basename(mediaPath).match(/\bS(\d{1,2})\s*E(\d{1,3})\b/i) || path.basename(mediaPath).match(/\b(\d{1,2})x(\d{1,3})\b/i);
      if (ep) value = { type:"series", imdbId:base.imdbId, season:+ep[1], episode:+ep[2] };
    }
  }
  externalPathIdentity.set(mediaPath, { until:Date.now() + 5 * 60_000, value });
  return value;
}
async function persistExternalPlayerState(state) {
  if (!state?.external || !state.playing || !state.item?.path || state.position == null || state.duration == null) return false;
  const identity = await identityFromHostPath(state.item.path);
  if (!identity) return false;
  const saved = saveProgress({ ...identity, name:state.item.name || identity.name, position:state.position, duration:state.duration });
  state.item = { ...state.item, ...saved };
  state.recovered = true;
  return true;
}

const PLAYABLE_CONTIGUOUS_RATIO = .05;
async function pieceStates(torrent) {
  const r = await qbit(`/api/v2/torrents/pieceStates?hash=${encodeURIComponent(torrent.hash)}`);
  if (!r.ok) throw new Error(`could not inspect download buffer (${r.status})`);
  return r.json();
}
function contiguousPieceRange(torrent, pieces, first = 0, last = pieces.length - 1, size = torrent.size) {
  let firstMissing = first;
  while (firstMissing <= last && pieces[firstMissing] === 2) firstMissing++;
  const bytes = Math.min(size, Math.max(0, firstMissing - first) * torrent.piece_size);
  const ratio = size ? bytes / size : 0;
  return { bytes, ratio, playable: ratio >= PLAYABLE_CONTIGUOUS_RATIO };
}
async function contiguousStart(torrent) {
  if (torrent.progress >= 1) return { bytes: torrent.size, ratio: 1, playable: true };
  return contiguousPieceRange(torrent, await pieceStates(torrent));
}

async function downloadingVideo(hash) {
  if (!/^[a-f0-9]{40}$/i.test(hash || "")) throw new Error("invalid torrent");
  const r = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(hash)}`);
  const [torrent] = r.ok ? await r.json() : [];
  if (!torrent) throw new Error("download was not found");
  const buffer = await contiguousStart(torrent);
  if (!buffer.playable) throw new Error(`Waiting for a continuous first 5% (currently ${(buffer.ratio * 100).toFixed(1)}%)`);
  const content = path.resolve(torrent.content_path || "");
  if (!content.startsWith("/data/")) throw new Error("download path is outside the media folder");
  return { file: pickVideo(content), name: torrent.name, progress: torrent.progress, buffered: buffer.ratio };
}

function directHashFor(item) {
  const direct = directDownloads();
  return Object.entries(direct).find(([, d]) => d.imdbId === item.imdbId
    && (d.type === item.type || (item.type === "series" && d.type === "seasonPack"))
    && (item.type !== "series" || (+d.season === +item.season && (d.type === "seasonPack" || +d.episode === +item.episode))))?.[0] || null;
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
// Two layers, on purpose:
//   watch.json      the *latest* state per media identity — what resume reads
//   watch-log.json  an append-only log of viewing sessions, never overwritten
// VLC walks through a queue on its own, so a single evening produces progress
// for several episodes. Keeping only the newest position per key (the old
// behaviour) meant every episode VLC advanced to overwrote nothing and was
// remembered as nothing: the log is what makes that cumulative.
const watchKey = (b) => b.key
  || (b.type === "movie" ? b.imdbId : b.type === "file" ? `file:${b.file}` : `${b.imdbId}:${b.season}:${b.episode}`);
// 95% is where the credits usually start, and it is the same threshold resume
// has always used to decide a title is done rather than interrupted.
const FINISHED_RATIO = 0.95;
const isFinished = (e) => !!e && (e.watched === true || e.finished === true
  || (!!e.duration && !!e.position && e.position >= e.duration * FINISHED_RATIO));
// Two plays of the same episode further apart than this are two sessions; a
// tighter window would split one interrupted evening into noise.
const SESSION_GAP = 6 * 60 * 60_000;

let watchLog = fs.existsSync(WATCH_FILE) ? JSON.parse(fs.readFileSync(WATCH_FILE, "utf8")) : {};
let watchEvents = (() => {
  try { const v = JSON.parse(fs.readFileSync(WATCH_LOG_FILE, "utf8")); return Array.isArray(v) ? v : []; }
  catch { return []; }
})();
let watchEventsDirtyAt = 0;
const WATCH_EVENT_LIMIT = 5000;

function persistWatchState() { fs.writeFileSync(WATCH_FILE, JSON.stringify(watchLog, null, 1)); }
function persistWatchEvents(force = false) {
  // Playback reports every two seconds. Position-only updates can wait; a new
  // session or a finished episode is history and is written immediately.
  const now = Date.now();
  if (!force && now - watchEventsDirtyAt < 15_000) return;
  watchEventsDirtyAt = now;
  if (watchEvents.length > WATCH_EVENT_LIMIT) watchEvents = watchEvents.slice(-WATCH_EVENT_LIMIT);
  try { fs.writeFileSync(WATCH_LOG_FILE, JSON.stringify(watchEvents)); } catch (e) { console.error("watch log:", e.message); }
}

function lastEventFor(key) {
  for (let i = watchEvents.length - 1; i >= 0; i--) if (watchEvents[i].key === key) return watchEvents[i];
  return null;
}

// One event per viewing session. Position updates extend the open session;
// anything else (a later evening, a rewatch of a finished episode) starts a new
// one, so the log grows and nothing that was watched is ever lost.
function recordWatchEvent(entry, { ended = false, marked = false } = {}) {
  const now = Date.now();
  const done = ended || isFinished(entry);
  const open = lastEventFor(entry.key);
  // Going backwards is the only thing that starts a second session inside the
  // window: an episode reports every two seconds, and the last few reports of a
  // file all sit past the finished threshold — they belong to the session that
  // just ended, not to a new one each.
  const rewind = (open?.position || 0) - (entry.position ?? 0);
  const restart = !!open && (rewind > 600 || ((entry.position ?? 0) < 60 && (open.position || 0) > 120));
  const continues = open && !marked && !restart && now - open.at < SESSION_GAP;
  if (continues) {
    Object.assign(open, {
      position: entry.position ?? open.position, duration: entry.duration ?? open.duration,
      at: now, finished: open.finished || done,
    });
    persistWatchEvents(done);
    return open;
  }
  watchEvents.push({
    key: entry.key, type: entry.type, imdbId: entry.imdbId || null,
    season: entry.season ?? null, episode: entry.episode ?? null, file: entry.file || null,
    name: entry.name || "", seriesName: entry.seriesName || "",
    position: entry.position ?? null, duration: entry.duration ?? null,
    startedAt: now, at: now, finished: done, marked: marked || undefined,
  });
  persistWatchEvents(true);
  return watchEvents[watchEvents.length - 1];
}

function saveProgress(b, { ended = false } = {}) {
  const key = watchKey(b);
  const previous = watchLog[key];
  const entry = { ...previous, ...b, key, updatedAt: Date.now() };
  // The player reports an end-of-file explicitly (VLC only advances a queue at
  // the end of a track), so an episode knows it finished even though the last
  // sampled position was a couple of seconds short of the duration.
  if (ended) { entry.finished = true; if (entry.duration) entry.position = entry.duration; }
  // Watching it again clears the flag: `finished` describes where playback is,
  // not a permanent verdict. A hand-set "watched" mark is the user's own claim
  // and is left alone.
  else entry.finished = !!entry.duration && entry.position >= entry.duration * FINISHED_RATIO;
  watchLog[key] = entry;
  persistWatchState();
  recordWatchEvent(entry, { ended });
  return entry;
}
function markWatched(b, watched) {
  const key = watchKey(b);
  const entry = { ...watchLog[key], ...b, key, watched: !!watched, updatedAt: Date.now() };
  if (!watched) entry.finished = false;
  watchLog[key] = entry;
  persistWatchState();
  recordWatchEvent(entry, { ended: !!watched, marked: true });
  return entry;
}
function discardWatch(b) {
  const key = watchKey(b);
  const removed = delete watchLog[key];
  if (removed) persistWatchState();
  // Forgetting a resume position is not a claim that the evening never
  // happened, but leaving the session in the log would resurrect the card.
  const before = watchEvents.length;
  watchEvents = watchEvents.filter((event) => event.key !== key);
  if (watchEvents.length !== before) persistWatchEvents(true);
  return { removed };
}

function watchEntry(entry) {
  // A raw Library file has no Cinemeta poster. Its generated frame is already
  // used in Library, so expose that exact thumbnail to History too instead of
  // leaving a blank card after playback has been recorded.
  if (entry?.type === "file" && entry.file && !entry.poster)
    return { ...entry, poster: `/api/thumb?v=2&file=${encodeURIComponent(entry.file)}` };
  return entry;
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
// OpenSubtitles' legacy REST endpoint needs no API key, and its hash search
// matches the exact release rather than guessing from a filename.
const OPENSUBTITLES = "https://rest.opensubtitles.org";
const SUB_LANGUAGES = { eng:"English", spa:"Spanish", fre:"French", ger:"German", dut:"Dutch", ita:"Italian",
  por:"Portuguese", pob:"Portuguese (BR)", swe:"Swedish", dan:"Danish", nor:"Norwegian", fin:"Finnish",
  pol:"Polish", tur:"Turkish", rus:"Russian", ara:"Arabic", heb:"Hebrew", gre:"Greek", cze:"Czech",
  hun:"Hungarian", rum:"Romanian", per:"Persian", chi:"Chinese", jpn:"Japanese", kor:"Korean" };

function osdbHash(file) {
  // OpenSubtitles hash: 64-bit sum of the file size and the first and last 64 KiB.
  const CHUNK = 65536;
  const stat = fs.statSync(file);
  if (stat.size < CHUNK * 2) return null;
  const fd = fs.openSync(file, "r");
  try {
    let hash = BigInt(stat.size);
    const buffer = Buffer.alloc(CHUNK);
    for (const position of [0, stat.size - CHUNK]) {
      fs.readSync(fd, buffer, 0, CHUNK, position);
      for (let offset = 0; offset < CHUNK; offset += 8)
        hash = (hash + buffer.readBigUInt64LE(offset)) & 0xffffffffffffffffn;
    }
    return { hash: hash.toString(16).padStart(16, "0"), size: stat.size };
  } finally { fs.closeSync(fd); }
}

async function openSubtitlesSearch(segments) {
  const r = await fetch(`${OPENSUBTITLES}/search/${segments.join("/")}`, {
    headers: { "X-User-Agent": "TemporaryUserAgent", "Accept": "application/json" },
    redirect: "manual",
    signal: AbortSignal.timeout(20_000),
  });
  if (r.status >= 300 && r.status < 400) throw new Error("OpenSubtitles redirected the search away");
  if (!r.ok) throw new Error(`OpenSubtitles → ${r.status}`);
  const body = await r.json();
  return Array.isArray(body) ? body : [];
}

async function searchSubtitles({ query, lang, season, episode, file }) {
  const language = SUB_LANGUAGES[lang] ? lang : "eng";
  const results = new Map();
  const collect = (rows) => {
    for (const row of rows) {
      if (!row.SubDownloadLink || !/^(srt|ass|ssa|sub)$/i.test(row.SubFormat || "")) continue;
      const id = row.IDSubtitleFile || row.SubDownloadLink;
      if (!results.has(id)) results.set(id, {
        id,
        name: row.SubFileName || row.MovieReleaseName || "subtitle",
        release: row.MovieReleaseName || "",
        movie: [row.MovieName, row.SeriesSeason && `S${String(row.SeriesSeason).padStart(2, "0")}E${String(row.SeriesEpisode).padStart(2, "0")}`].filter(Boolean).join(" · "),
        downloads: +row.SubDownloadsCnt || 0,
        rating: +row.SubRating || 0,
        hearingImpaired: row.SubHearingImpaired === "1",
        matchedByHash: row.MatchedBy === "moviehash",
        format: (row.SubFormat || "srt").toLowerCase(),
        lang: language,
        url: row.SubDownloadLink,
      });
    }
  };
  // The hash match is the reliable one: same cut, same frame rate, in sync.
  if (file) {
    try {
      const fingerprint = osdbHash(file);
      if (fingerprint) collect(await openSubtitlesSearch(
        [`moviebytesize-${fingerprint.size}`, `moviehash-${fingerprint.hash}`, `sublanguageid-${language}`]));
    } catch {}
  }
  if (query) {
    // OpenSubtitles' REST host answers an upper-cased path with a broken
    // redirect (Location: http://_/…), which surfaces as "fetch failed".
    // Search is case-insensitive, so normalise before asking.
    const segments = [`query-${encodeURIComponent(String(query).toLowerCase())}`];
    if (season) segments.push(`season-${+season}`);
    if (episode) segments.push(`episode-${+episode}`);
    segments.push(`sublanguageid-${language}`);
    try { collect(await openSubtitlesSearch(segments)); } catch (e) { if (!results.size) throw e; }
  }
  // Hash matches first, then whatever the most people actually downloaded.
  return [...results.values()]
    .sort((a, b) => (b.matchedByHash - a.matchedByHash) || (b.downloads - a.downloads))
    .slice(0, 40);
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
      // This is a single-file app shell. Never leave a user on an old shell
      // after a live improvement; the small static vendor file remains cached.
      res.writeHead(200, { "Content-Type": "text/html", "Cache-Control": "no-store" });
      return res.end(fs.readFileSync(path.join(__dirname, "index.html")));
    }
    if (u.pathname === "/api/rows") return json(res, 200, rowsCache || (await loadRows()));
    if (u.pathname === "/api/catalog")
      return json(res, 200, await fetchCatalog(q.addon, q.type, q.id, { genre: q.genre, skip: q.skip, search: q.search }));
    if (u.pathname === "/api/meta") return json(res, 200, await fetchFullMeta(q.addon, q.type, q.id));
    if (u.pathname === "/api/rating") return json(res, 200, { rating: await imdbRating(q.imdbId, q.type) });
    if (u.pathname === "/api/state") return json(res, 200, await state());
    if (u.pathname === "/api/series-state") return json(res, 200, await seriesState(q.imdbId));
    if (u.pathname === "/api/stream") return serveFile(req, res, await mediaPath(q));
    if (u.pathname === "/api/library") return json(res, 200, await library());
    if (u.pathname === "/api/library-match") return json(res, 200, await resolveLibraryMatch(q.file));
    if (u.pathname === "/api/library-file" && req.method === "POST") {
      const { action, file, destination } = await readBody(req);
      // The host agent performs the actual mutation, under its strict ~/Media
      // guard. The catalog container mounts media read-only by design.
      if (!['delete', 'move'].includes(action)) throw new Error("invalid library action");
      const result = await agentRpc(`library.${action}`, action === "move" ? { file, destination } : { file });
      libraryCache = null; libraryIdentityCache = null;
      return json(res, 200, result);
    }
    if (u.pathname === "/api/library-files" && req.method === "POST") {
      const { action, files } = await readBody(req);
      if (action !== "delete-many" || !Array.isArray(files)) throw new Error("invalid bulk library action");
      // The host agent validates every resolved file against ~/Media; the
      // read-only catalog container never receives authority to remove
      // arbitrary host paths.
      const result = await agentRpc("library.deleteMany", { files });
      libraryCache = null; libraryIdentityCache = null;
      return json(res, 200, result);
    }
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
      const resumable = e && e.position > 30 && !isFinished(e);
      const start = resumable ? Math.max(Math.floor(e.position) - 5, 0) : 0;
      const downloadHash = directHashFor(b);
      const playlist = b.type === "file" ? libraryFolderPlaylist(b, file) : await seriesPlaylist(b, file);
      const d = await agentRpc("player.play", { path: file, start, item: { ...b, ...(downloadHash && { downloadHash }) }, playlist });
      if (!d?.ok) throw new Error(d?.error || "play-agent not reachable on the laptop");
      return json(res, 200, { ok: true, start, player: d.player, queued: Math.max(0, playlist.length - 1) });
    }
    if (u.pathname === "/api/player") {
      // The agent owns the desktop player; expose its live state and controls as
      // a deliberately tiny proxy so the browser never needs host access.
      const action = q.action;
      const value = action === "add" ? libraryPath(q.file).replace(/^\/data\//, "/home/ard/") : q.value;
      let d;
      if (q.playlist) d = await agentRpc("player.getPlaylist");
      else if (q.subtitles) d = await agentRpc("player.getSubtitles");
      else if (q.audio) d = await agentRpc("player.getAudioTracks");
      else if (q.displays) d = await agentRpc("player.getDisplays");
      else if (q.audioOutputs) d = await agentRpc("system.getAudioOutputs");
      else if (q.bluetooth) d = await agentRpc("system.getBluetooth");
      else if (action) d = await agentRpc("player.command", { command: action, ...(value != null && { value }) });
      else { d = await agentRpc("player.getState"); await persistExternalPlayerState(d); }
      return json(res, 200, d);
    }
    if (u.pathname === "/api/queue" && req.method === "POST") {
      const b = await readBody(req);
      const file = await mediaPath(b);
      const d = await agentRpc("player.command", { command: "add", value: file.replace(/^\/data\//, "/home/ard/") });
      if (!d?.ok) throw new Error(d?.error || "VLC is not available for queueing");
      return json(res, 200, { ok: true });
    }
    if (u.pathname === "/api/redshift" && req.method === "POST") {
      const d = await agentRpc("system.redshiftOff");
      return json(res, 200, d);
    }
    if (u.pathname === "/api/watch")
      return json(res, 200, Object.values(watchLog).sort((a, b) => b.updatedAt - a.updatedAt).map(watchEntry));
    if (u.pathname === "/api/watch-log") {
      const limit = Math.min(Math.max(+q.limit || 200, 1), WATCH_EVENT_LIMIT);
      return json(res, 200, watchEvents.slice(-limit).reverse());
    }
    if (u.pathname === "/api/downloaded") return json(res, 200, await downloadedTitles());
    if (u.pathname === "/api/progress" && req.method === "POST") {
      const b = await readBody(req);
      return json(res, 200, saveProgress(b, { ended: b.ended === true }));
    }
    if (u.pathname === "/api/progress-path" && req.method === "POST") {
      const b = await readBody(req);
      const identity = await identityFromHostPath(b.path);
      if (!identity) return json(res, 404, { error: "media identity is unavailable" });
      return json(res, 200, saveProgress({ ...identity, name: b.name || identity.name, position:b.position, duration:b.duration },
                                         { ended: b.ended === true }));
    }
    if (u.pathname === "/api/watch-mark" && req.method === "POST") {
      const b = await readBody(req);
      return json(res, 200, markWatched(b, b.watched !== false));
    }
    if (u.pathname === "/api/watch-discard" && req.method === "POST")
      return json(res, 200, discardWatch(await readBody(req)));
    if (u.pathname === "/api/subs") return json(res, 200, await listSubs(q));
    if (u.pathname === "/api/downloads") {
      // EVERYTHING in qBittorrent — full visibility, active stuff first
      const r = await qbit("/api/v2/torrents/info?filter=all");
      const list = r.ok ? await r.json() : [];
      const active = (t) => t.state.includes("DL") || t.state === "downloading" || t.state === "metaDL";
      list.sort((a, b) => active(b) - active(a) || (a.progress === 1) - (b.progress === 1) || b.added_on - a.added_on);
      // A finished download that Radarr/Sonarr (or a manual move) relocated into
      // ~/Media leaves qBittorrent reporting 0% / missingFiles forever. The file
      // is right there, so say so instead of showing a scary stalled bar.
      const shelved = new Map();
      try {
        for (const item of await library()) {
          shelved.set(item.base.toLowerCase(), item);
          shelved.set(`size:${item.size}`, item);
        }
      } catch {}
      return json(res, 200, await Promise.all(list.map(async (t) => {
        const stalled = /missing|error/i.test(t.state);
        // Name is the reliable signal; size alone only counts when qBittorrent
        // has already lost the files, so a coincidence cannot mislabel a live
        // download as complete.
        const inLibrary = (t.progress < 1 || stalled)
          ? (shelved.get(String(t.name).toLowerCase()) || (stalled ? shelved.get(`size:${t.size}`) : null))
          : null;
        let buffer = { ratio: t.progress >= 1 ? 1 : 0, playable: t.progress >= 1 };
        if (t.content_path && t.progress < 1) try { buffer = await contiguousStart(t); } catch {}
        return {
          hash: t.hash, name: t.name, progress: t.progress, dlspeed: t.dlspeed, upspeed: t.upspeed,
          eta: t.eta, size: t.size, state: t.state, ratio: Math.round(t.ratio * 100) / 100,
          seeds: t.num_seeds, seedsTotal: t.num_complete, peers: t.num_leechs, peersTotal: t.num_incomplete,
          buffered: buffer.ratio, playable: !!t.content_path && buffer.playable,
          inLibrary: inLibrary ? { file: inLibrary.file, name: inLibrary.name, size: inLibrary.size } : null,
        };
      })));
    }
    if (u.pathname === "/api/download-buffer") {
      if (!/^[a-f0-9]{40}$/i.test(q.hash || "")) throw new Error("invalid torrent");
      const r = await qbit(`/api/v2/torrents/info?hashes=${encodeURIComponent(q.hash)}`);
      const [torrent] = r.ok ? await r.json() : [];
      if (!torrent) throw new Error("download was not found");
      return json(res, 200, { hash: torrent.hash, progress: torrent.progress, ...(await contiguousStart(torrent)) });
    }
    if (u.pathname === "/api/torrent-files") {
      // qBittorrent exposes the individual files of a season pack.  Keep this
      // endpoint deliberately narrow: a caller can inspect only one validated
      // torrent hash, never an arbitrary filesystem path.
      if (!/^[a-f0-9]{40}$/i.test(q.hash || "")) throw new Error("invalid torrent");
      const r = await qbit(`/api/v2/torrents/files?hash=${encodeURIComponent(q.hash)}`);
      if (!r.ok) throw new Error(`qBittorrent files → ${r.status}`);
      const files = await r.json();
      return json(res, 200, files.map((f) => ({
        index: f.index, name: f.name, size: f.size, progress: f.progress,
        priority: f.priority,
      })));
    }
    if (u.pathname === "/api/torrent-file-bulk" && req.method === "POST") {
      // Choosing "episodes 21 to 24" from a season pack is one decision, not
      // one request per file — and the skipped ones must be switched off in the
      // same breath or qBittorrent keeps pulling the whole pack.
      const { hash, select = [], skip = [] } = await readBody(req);
      if (!/^[a-f0-9]{40}$/i.test(hash || "")) throw new Error("invalid torrent");
      const clean = (list) => [...new Set((Array.isArray(list) ? list : [])
        .map(Number).filter((n) => Number.isInteger(n) && n >= 0))];
      const wanted = clean(select), unwanted = clean(skip).filter((i) => !wanted.includes(i));
      if (!wanted.length && !unwanted.length) throw new Error("choose at least one file");
      for (const [ids, priority] of [[wanted, "1"], [unwanted, "0"]]) {
        if (!ids.length) continue;
        const r = await qbit("/api/v2/torrents/filePrio", { hash, id: ids.join("|"), priority });
        if (!r.ok) throw new Error(`qBittorrent refused the file selection (${r.status})`);
      }
      await makeSequential(hash);
      return json(res, 200, { ok: true, selected: wanted.length, skipped: unwanted.length });
    }
    if (u.pathname === "/api/torrent-file" && req.method === "POST") {
      const { hash, index, priority } = await readBody(req);
      if (!/^[a-f0-9]{40}$/i.test(hash || "")) throw new Error("invalid torrent");
      if (!Number.isInteger(+index) || +index < 0) throw new Error("invalid file index");
      // qBittorrent: 0 excludes a file; 1 normal, 6 high, 7 maximum priority.
      const allowed = new Set([0, 1, 6, 7]);
      if (!allowed.has(+priority)) throw new Error("invalid file priority");
      const r = await qbit("/api/v2/torrents/filePrio", { hash, id: String(index), priority: String(priority) });
      if (!r.ok) throw new Error(`qBittorrent priority change → ${r.status}`);
      // The torrent remains sequential even after individual file choices.
      await makeSequential(hash);
      return json(res, 200, { ok: true });
    }
    if (u.pathname === "/api/play-download" && req.method === "POST") {
      const { hash } = await readBody(req);
      const d = await downloadingVideo(hash);
      const result = await agentRpc("player.play", { path: d.file, start: 0,
        item: { type: "file", file: `download:${hash}`, downloadHash: hash, name: d.name } });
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
      let formerPath;
      if (type === "movie") {
        const m = await findMovie(imdbId);
        if (!m?.movieFile) throw new Error("no file to delete");
        formerPath = m.movieFile.path;
        await arr(RADARR, `/api/v3/moviefile/${m.movieFile.id}`, "DELETE");
      } else {
        const s = await findSeries(imdbId);
        if (!s) throw new Error("series not in library");
        const eps = await arr(SONARR, `/api/v3/episode?seriesId=${s.id}`);
        const ep = eps.find((e) => e.seasonNumber === +season && e.episodeNumber === +episode);
        if (!ep?.episodeFileId) throw new Error("no file to delete");
        formerPath = (await arr(SONARR, `/api/v3/episodefile/${ep.episodeFileId}`))?.path;
        await arr(SONARR, `/api/v3/episodefile/${ep.episodeFileId}`, "DELETE");
      }
      // Arr owns its media-file records; the host agent only removes now-empty
      // directories after Arr has removed the actual file.
      let pruned = [];
      if (formerPath) {
        // The Arr API can acknowledge just before its file operation finishes.
        // Wait briefly for that boundary, then prune through the host agent.
        for (const delay of [0, 150, 450]) {
          if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
          const result = await agentRpc("library.prune", { path: formerPath.replace(/^\/data\//, "/home/ard/") });
          pruned = result.pruned || [];
          if (pruned.length || !fs.existsSync(formerPath)) break;
        }
      }
      return json(res, 200, { ok: true, pruned });
    }
    if (u.pathname === "/api/torrent" && req.method === "POST") {
      // pause / resume / delete(+files) — full control over qBittorrent from the UI
      const { hash, action } = await readBody(req);
      if (action === "delete") {
        await qbit("/api/v2/torrents/delete", { hashes: hash, deleteFiles: "true" });
      } else if (action === "forget") {
        // Used for downloads whose file already lives in ~/Media: drop the
        // stale qBittorrent entry without touching the library copy.
        await qbit("/api/v2/torrents/delete", { hashes: hash, deleteFiles: "false" });
      } else {
        // qBittorrent 5.x renamed pause/resume → stop/start; try new name, fall back
        const names = action === "pause" ? ["stop", "pause"] : ["start", "resume"];
        for (const n of names) if ((await qbit(`/api/v2/torrents/${n}`, { hashes: hash })).ok) break;
      }
      return json(res, 200, { ok: true });
    }
    if (u.pathname === "/api/sub") return serveSub(res, q.f);
    if (u.pathname === "/api/web") {
      // A small proxy onto the agent: the browser lives on the laptop, and the
      // phone sends an address, a site + search, or one control id.  What the
      // controls ARE comes back from the agent (from .drive/plugins/tv.plugin.ts),
      // so a new site becomes new buttons here without touching this file.
      if (req.method === "POST") {
        const b = await readBody(req);
        if (b.action === "open") {
          const target = String(b.url || "").trim();
          // A site id with a query means "search that site" — YouTube's own
          // results are far better than a search engine's.
          const params = b.site && !target ? { site: b.site, search: b.search || undefined }
            : { url: /^https?:\/\//i.test(target) ? target
                : /^[\w.-]+\.[a-z]{2,}(\/|$)/i.test(target) ? `https://${target}`
                : "", search: /^https?:\/\/|^[\w.-]+\.[a-z]{2,}(\/|$)/i.test(target) ? undefined : target };
          const d = await agentRpc("web.open", { ...params, display: b.display });
          if (d.ok && d.url) rememberWebPage(d.url, b.title || d.video || d.title);
          return json(res, 200, d);
        }
        if (b.action === "results") return json(res, 200, await agentRpc("web.results"));
        return json(res, 200, await agentRpc("web.command", { action: b.action, value: b.value }));
      }
      // The laptop being asleep or the browser tooling restarting is a status to
      // show, not a failed request — the Web tab polls this.
      const state = await agentRpc("web.getState").catch((e) => ({ available: false, error: e.message }));
      return json(res, 200, { ...state, history: webHistory });
    }
    if (u.pathname === "/api/subtitle-search") {
      // The player reports a host path (/home/ard/…); this container sees the
      // same tree at /data/… and only needs to read it for the hash.
      const hostPath = typeof q.path === "string" ? q.path : "";
      const local = hostPath.startsWith("/home/ard/") ? hostPath.replace("/home/ard/", "/data/") : "";
      const file = local && fs.existsSync(local) && fs.statSync(local).isFile() ? local : "";
      const items = await searchSubtitles({ query: q.query, lang: q.lang, season: q.season, episode: q.episode, file });
      return json(res, 200, { items, languages: SUB_LANGUAGES, hashed: !!file });
    }
    if (u.pathname === "/api/subtitle-install" && req.method === "POST") {
      // The agent owns the filesystem next to the media and the player itself,
      // so it downloads and applies; this route only validates and forwards.
      const b = await readBody(req);
      if (!/^https:\/\/[\w.-]*opensubtitles\.org\//.test(b.url || "")) throw new Error("unsupported subtitle source");
      const d = await agentRpc("subtitles.install", {
        url: b.url, path: b.path, name: b.name, lang: b.lang, format: b.format, reload: b.reload !== false,
      });
      return json(res, 200, d);
    }
    if (u.pathname === "/api/sources") return json(res, 200, await sources(q));
    if (u.pathname === "/api/grab" && req.method === "POST") {
      const { type, guid, indexerId, torrentioHash, torrentioFileIdx, imdbId, season, episode, name, poster, seasonPack } = await readBody(req);
      let download;
      if (torrentioHash) download = await grabTorrentio(torrentioHash, torrentioFileIdx, { type, imdbId, season, episode, name, poster });
      else if (seasonPack) download = await grabSeasonPack(guid, indexerId, { imdbId, season, name, poster });
      else await grab(type, guid, indexerId);
      kickSequentialEnforcement();
      return json(res, 200, { ok: true, download });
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
