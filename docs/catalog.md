# Catalog (`:7676`)

A Stremio-style front end over the stack. Two files, zero build step:
`catalog/server.js` (Node HTTP server, one runtime dep) and `catalog/index.html`
(vanilla JS + CSS). It runs in a `node:20-alpine` container with `./catalog` mounted at
`/app` and `/home/ard` mounted read-only at `/data` — the same `/data` view Sonarr/Radarr
have, so files can be streamed straight off disk without copying.

## Iron rules

These came from use, and breaking them is a bug:

1. **Nothing downloads automatically, ever.** Every series/movie is added to
   Sonarr/Radarr with `monitored: false` and `searchForMovie` / `searchForMissingEpisodes`
   off, so RSS and `grab-missing.py` can never grab anything on their own.
2. **Every download starts from the source picker.** ⬇ runs an arr *interactive* search
   (`/api/v3/release`) and lists candidate releases with quality, size, seeders/leechers and
   indexer. Only the release you click is grabbed. Releases are deduplicated across indexers
   by infohash (keeping the best-seeded copy, showing "+N indexers").
3. **Per-episode granularity.** A series is never grabbed whole — you pick a season, then an
   episode, then a release for that episode.
4. **Everything is sequential.** A background loop forces `sequentialDownload` and
   `firstLastPiecePrio` on every torrent, so ▶ works while a file is still downloading.
5. **Full qBittorrent visibility.** The downloads drawer lists *all* torrents (not just
   active ones) with speed, seeds/peers, ETA and pause / resume / delete+files.

## Playback

▶ defaults to the **laptop** (HDMI → TV) via the play agent — see [playback.md](playback.md).
⧉ streams in the browser instead: `/api/stream` serves the file with HTTP Range support
(206), falling back to the largest video file inside the still-incomplete download directory
(via the arr queue's `outputPath`) when there's no imported file yet. Bazarr subtitles are
found next to the video and converted srt → vtt on the fly.

Resume positions and history live in `catalog/watch.json` (git-ignored). Both the browser
player and the laptop player POST to `/api/progress`, so Continue Watching is identical
either way.

## Catalog sources

`catalog/addons.json` is a list of Stremio addon manifest URLs — Cinemeta (Popular / New /
Featured) and Torrentio by default; "+ addon" in the UI appends to it. Rows come from each
addon's `/catalog/<type>/<id>.json`, detail from `/meta/<type>/<id>.json`. Catalogs whose
`extra` marks *genre*, *search* or *skip* as required are still listed — those are safe to
omit, and Cinemeta's "New" row is one of them.

## HTTP API

| Route | Purpose |
|---|---|
| `GET /api/rows`, `/api/catalog`, `/api/meta` | addon catalogs and detail |
| `GET /api/state`, `/api/series-state` | per-title / per-episode badges (wanted, downloading %, library). `series-state` also merges Sonarr's TVDB title + air date over Cinemeta's, which lags for freshly aired episodes ("TBA") |
| `GET /api/sources` → `POST /api/grab` | interactive search, then grab exactly one release |
| `GET /api/stream`, `/api/subs`, `/api/sub` | browser playback |
| `GET /api/watch`, `POST /api/progress`, `/api/watch-mark` | history / resume |
| `POST /api/play`, `/api/play-download`, `GET /api/player` | laptop playback via the agent |
| `GET /api/downloads`, `POST /api/torrent` | qBittorrent listing and control |
| `GET /api/space`, `POST /api/delete-file` | free space, reclaim it per movie/episode |
| `POST /api/redshift` | `pkill redshift` on the host, before watching |
| `GET /api/library`, `/api/thumb`, `POST /api/addons` | library list, poster cache, addon list |

## Speed

Three things are done to make grabs finish sooner: the source picker sorts by seeders and
shows them, so poor swarms are avoidable; `trackers_best.txt` from
[ngosang/trackerslist](https://github.com/ngosang/trackerslist) is refreshed daily into
qBittorrent's global "add trackers" preference *and* injected into running public torrents;
and cross-indexer duplicates are merged so the visible list is real distinct releases.

## Gotchas

- qBittorrent 5.x renamed `/torrents/pause|resume` to `stop|start`; the server tries the new
  name first and falls back.
- The container must run as `${PUID}:${PGID}`, or `watch.json` and `addons.json` end up
  root-owned and unwritable from the host.
- The downloads drawer re-renders every few seconds. Two-step "click again to confirm"
  buttons therefore keep their armed state in a JS variable keyed by item id
  (`armOrRun()`), never on the DOM node — a re-render between the two clicks used to eat
  the confirmation.
- A `<video>` streaming an MKV often reports `duration: Infinity`; progress reports must
  send `position` regardless and only include `duration` when it's finite, or resume
  positions get corrupted.
