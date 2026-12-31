# ~/web/tv — Home media stack

The Raspberry Pi behind the TV is a system of its own: **[PI_TV.md](PI_TV.md)**.

Self-hosted media automation: **Jellyfin** (watch) ← **Sonarr/Radarr** (find) ← **Prowlarr** (indexers)
→ **qBittorrent** (download), with **Jellyseerr** (requests) and **Homarr** (dashboard).
Built on the patterns of [AdrienPoupa/docker-compose-nas](https://github.com/AdrienPoupa/docker-compose-nas)
(a copy lives in `./reference` for provenance, git-ignored).

**Catalog** (`:7676`, `./catalog/`) is a Stremio-style front end over Stremio addon catalogs
(Cinemeta Popular/New/Featured + any community addon via “+ addon” / `catalog/addons.json`).
Nothing downloads automatically — ever: ⬇ opens a **source picker** (interactive search through
the Prowlarr indexers: quality, size, seeders, indexer) and only the release you click gets
grabbed, via Radarr/Sonarr → qBittorrent → imported for Jellyfin. Torrents are forced
**sequential** so ▶ works while still downloading; the player resumes where you left off
(history in `catalog/watch.json`, Continue Watching + History rows), serves Bazarr subtitles,
and falls back to Jellyfin for browser-hostile codecs. Header shows free disk space and a
downloads drawer with **everything** in qBittorrent (pause/resume/delete + files); library
files can be deleted per episode/movie (🗑) to free space. All series/movies were unmonitored
on 2026-07-20 so RSS + `grab-missing.py` can't auto-grab anything.
▶ plays on the **laptop** (HDMI → TV) through a host-side agent; ⧉ streams in the browser.
Details: **[docs/catalog.md](docs/catalog.md)** and **[docs/playback.md](docs/playback.md)**.

## Layout
```
docker-compose.yml   the whole stack (one `name: tv` project)
.env / .env.example  secrets + PUID/PGID/TZ  (.env is git-ignored)
catalog/             the Stremio-style app: server.js + index.html, no build step
scripts/             play-agent.py (+ .service), unify-auth.py, grab-missing.py, drive.sh
docs/                catalog internals, playback/agent setup
v2/                  unfinished typed rewrite, not deployed — see v2/README.md
config/ homarr/      container-owned runtime state (git-ignored)
reference/           upstream docker-compose-nas, for reference only (git-ignored)
```
Configs for the pre-existing apps deliberately live **outside** the repo (`~/arr/config/*`,
`~/jellyfin`) and media in `~/Media`; compose mounts them in place, so nothing is migrated.

## Setup
```sh
cp .env.example .env          # fill in keys: RADARR/SONARR from ~/arr/config/*/config.xml
npm --prefix catalog install  # one runtime dep (zustand, served to the browser)
docker compose up -d
```
Then install the host-side player agent — see [docs/playback.md](docs/playback.md).

## One login (the goal)
Everything uses **`ardeshir` / `ardeshir`**. No more root/admin confusion.
- **Now:** the same username+password is set on each app individually (`scripts/unify-auth.py`).
- **Phase 2 (with kaonia.com):** real single-sign-on via **Traefik + Authelia** — log in once, reach
  everything. This needs a hostname, so it's wired up when the Cloudflare token + DNS records exist
  (see "Phase 2" below). Until then, Jellyseerr already signs in with the Jellyfin account.

## Services & data (everything is PRESERVED in place)
| Service | Port | Config (reused) |
|---|---|---|
| Jellyfin | 8096 | `~/jellyfin/config`, `~/jellyfin/cache` |
| Sonarr | 8989 | `~/arr/config/sonarr` |
| Radarr | 7878 | `~/arr/config/radarr` |
| Prowlarr | 9696 | `~/arr/config/prowlarr` |
| qBittorrent | 8081 | `~/arr/config/qbittorrent` |
| Jellyseerr | 5055 | `~/arr/config/jellyseerr` |
| Bazarr (subtitles, new) | 6767 | `./config/bazarr` |
| Catalog (Stremio lists, new) | 7676 | `./catalog` (addons in `addons.json`) |
| Homarr (dashboard) | 7575 | `./homarr/appdata` |

Media: `~/Media` (Movies / TV Shows / Tutorials). Hardlink root: `/home/ard` → `/data`.
Access today: over ZeroTier at `10.175.228.152:<port>`, or Homarr at `:7575`.

## Cutover (redeploy onto this project)
The current stack runs from `~/arr` + the standalone `jellyfin` container + `~/launcher`.
This compose reuses the **same** config/media, so cutover is safe and reversible:
```sh
# stop the old layout
docker compose -f ~/arr/docker-compose.yml down
docker compose -f ~/launcher/docker-compose.yml down
docker rm -f jellyfin
# start the project
cd ~/web/tv && docker compose up -d
```
**Revert:** `docker compose -f ~/web/tv/docker-compose.yml down` then bring the old ones back up.
Data is untouched either way (same volumes).

## Phase 2 — true SSO (later, needs kaonia.com)
1. Cloudflare: add an **A record** `tv.kaonia.com → 10.175.228.152` (ZeroTier IP), grey-cloud (DNS only).
2. Create a Cloudflare **API token** (Zone:DNS:Edit) → put in `.env` (`CLOUDFLARE_DNS_API_TOKEN`).
3. `docker compose --profile proxy up -d` → Traefik gets real `*.kaonia.com` certs and Authelia
   forces one login in front of every app.

## Helper scripts (`./scripts/`)
- `play-agent.py` + `play-agent.service` — host-side player agent for ▶ (see
  [docs/playback.md](docs/playback.md)).
- `unify-auth.py` — set `ardeshir`/`ardeshir` on qBittorrent, Sonarr, Radarr, Prowlarr, Jellyfin.
- `grab-missing.py` — one-off manual backfill. Nothing auto-grabs; everything is unmonitored.
- `drive.sh` — drive a real browser against the UI (`~/web/browser`), for verifying UI fixes
  instead of guessing. Also installed as `~/.local/bin/drive`.
