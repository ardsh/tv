# Interfaces

One truth, four windows onto it: an HTTP API, a CLI, a single web page, and
the TV's own remote. All four are thin skins over the same verbs.

## The API (tvd, ports 80 and 7676)

Small enough to memorize:

```
GET  /status                     the whole world in one JSON (see below)
GET  /live                       /status as server-sent events: at once, at each change, every 15 s
GET  /find?q=…                   search titles      → [Title]
GET  /discover?genre=            browse rows        → [{shelf, addon, titles}] — one per catalog
                                 in every manifest of addons.catalogs (Cinemeta Popular/New/
                                 Featured + Netflix/HBO Max/Disney+/Prime Video/Apple TV+)
GET  /genres                     genres the catalogs can filter by
GET  /thumb/{key}                poster (302) or a frame from the file
GET  /shelves                    the library's rows → [{shelf, items}]
GET  /title/{id}                 meta + episodes + marks + local files
GET  /sources/{id}?s=&e=         ranked sources     → [Source]  (season packs tagged "pack")
GET  /sources/{id}?s=&pack=1     whole-season packs only (from the season's first episode's list)
POST /fetch      {source, identity} | {n} | {magnet}, keep?, play?, wake?, why
                                 keep:false = Play (temporary), true = Download
POST /fetch/{hash}/keep          a Play becomes a Download
POST /fetch/{hash}/pause         {paused} hold a download, or let it go on
GET  /fetches                    the fetches part of /status
POST /play       {key | path | url, start?, wake?}  on the TV (wake:false = don't
                                 touch TV power/input — for agents testing)
POST /ctl        {cmd, value?}               pause|seek|next|stop|sub|aud|vol
GET  /stream/{key}               Range/206 — phones watch directly (see policy below)
GET  /subs?key=&lang=            subtitle search (keyless addon), numbered; key defaults to what's on
POST /subs       {n} | {key, url, lang, id}   install + live sub-add
GET  /audio  ·  POST /audio {output}         speakers: TV HDMI / Bluetooth (PipeWire sinks)
POST /bluetooth/pair · /bluetooth/connect {mac} · /bluetooth/disconnect {mac}
POST /play       {url, name?}    a YouTube/any yt-dlp link, straight to mpv (key url:…)
DELETE /fetch/{hash}  ·  DELETE /item/{key}
GET  /events?since=&event=       the ndjson log, filterable (since = ISO time or 30m/3h/2d)
GET  /library                    every local file with its mark (milestone 3)
DELETE /mark/{key}               forget a position, keep the file
GET  /                           the web page
```

`GET /status` is the load-bearing endpoint — the whole design bends toward it:

```json
{
  "session": {"key":"tt0903747:5:14","name":"Ozymandias","position":1082,"duration":2843,"paused":false,"queue":["tt0903747:5:15"]},
  "fetches":  [{"hash":"…","name":"…","progress":0.41,"buffer":0.09,"playable":true,"rate":3400000}],
  "continue": [{"key":"tt…","name":"…","position":310,"duration":5400}],
  "disk":     {"free":412000000000,"total":1000000000000},
  "health":   {"mpv":true,"cec":true,"tempC":52,"throttled":false,"mem_free_mb":460}
}
```

One request tells a human, a page, or an agent everything. No other endpoint is
needed to understand the system — only to change it.

**Streaming a still-fetching item — the policy, stated.** One torrent, one
piece strategy: the sequential frontier belongs to whoever is watching, and
`/stream` never re-prioritizes pieces. A fetching item streams only up to its
contiguous frontier: a Range request past it gets `416` with a JSON body
`{"buffered": <byte>}`, and the web player caps its seekbar at the buffered
edge (exactly how the TV experience already behaves). Full random access is
for completed items. Two screens can therefore share a fetch only by watching
roughly the same region — an accepted limit of a one-household box, not a bug
to engineer around.

**Trust boundary — a decision, not an omission.** tvd answers on loopback, the
LAN address, and the ZeroTier address — enumerated interfaces (`bind`), never
whatever appears. systemd holds the ports (`tvd.socket`), so each connection is
checked as it comes in (`lets_in`): on one of those interfaces, and from a
private address or the same network. Inside that boundary there is no
authentication: this is a household appliance and every device on those
networks is household — deliberately the same trust model the stack has today.
Two backstops: destructive verbs are `realpath`-confined to `/media/tv`
whoever calls them, and if the ZeroTier network ever grows beyond household
devices, a static bearer token (`config.json`) gates the mutating verbs —
a five-line change, designed-for but not enabled on day one.

**Season packs.** A fetch is a torrent plus the files wanted from it. A pack
grab wants every episode of its season (samples, extras and other seasons in a
multi-season pack are skipped), downloads them front-first so E1 plays first,
pulls every episode's tail early so each one opens and seeks as soon as it
starts arriving, and links each episode into `Shows/<Name>/Season N/` the moment
it is whole. Grabbing another episode from a torrent we already hold adds that
file instead of starting over. Deleting one episode drops it from the fetch;
deleting the fetch drops the season.

**Subtitles.** Found through the keyless Stremio OpenSubtitles addon
(`opensubtitles-v3.strem.io`, configurable under `addons.subtitles`): no API key
or quota, the same HTTP+JSON shape as every other addon. `GET /subs?key=&lang=`
lists them, your `subtitle_langs` first (`eng`, `sqi`), then the closest
release-name match; `POST /subs {n}` downloads one to `/media/tv/subs/<key-hash>/`
and `sub-add`s it live. The phone's sheet lists the tracks already in the video
(embedded, sidecar, added) with Off first, and the online search below it; a
search that can't run (no internet, no catalog match) says why without hiding
the tracks. Saved subs re-attach every time the item plays (even
mid-fetch, when mpv reads a stream). A library file with no recorded identity
is matched to Cinemeta by its cleaned name + year, and only on an exact name
match: a wrong match is worse than none.

**Sound.** PipeWire sits between the players and the speakers. mpv (`alsa/pipewire`)
and Spotify Connect (librespot, shown as "Pi TV") both play into it, and it routes
to the TV's HDMI or a paired Bluetooth speaker. `GET /audio` lists the outputs and
known speakers, `POST /audio {output}` switches, and `POST /bluetooth/pair` scans
25 s for a speaker in pairing mode (preferring a JBL) and then pairs, trusts and
connects it. `POST /bluetooth/connect|disconnect {mac}` handles a known speaker.

## The CLI (`tv`)

A thin wrapper over the API, because shells — human and agent — are the native
habitat. Every command prints JSON with `-j`.

```
tv status
tv find "severance"
tv sources tt1234 -s 2 -e 3        # ranked list, numbered; persisted to state/last-sources.json
tv grab 1                          # resolves #1 from last-sources.json; `tv grab <infohash|magnet>` always works
tv play tt1234:2:3                 # resumes automatically
tv pause | tv seek +30 | tv next | tv stop
tv subs --find fa                  # search subs for what's playing, in Farsi
tv rm tt1234                       # delete media + forget fetch
tv events --since 2d
```

`tv find → tv sources → tv grab → tv play` is the whole evening.

## The web page

One static HTML file served by tvd — the current `index.html` proved the shape
(shelves, detail page with source picker, continue-watching rail, downloads
drawer, remote pane); this is its distilled reincarnation, still zero build
step. It renders `/status` and calls the verbs. Nothing on the page that isn't
a verb.

## The TV remote (CEC)

**What actually keeps the Samsung remote working (learned 2026-10-09).** The TV
forwards keys only to the device it believes is the *active source*, and shows
"Not Available" otherwise. Two things broke that belief: re-registering the
adapter on every tvd restart (each deploy made the TV forget us), and nobody
answering the TV's routing queries. tvd now (1) registers the adapter only when
it isn't already "Pi TV", and (2) runs its own follower on `/dev/cec*` (plain
ioctls, no root) that answers SET_STREAM_PATH / ROUTING_* / REQUEST_ACTIVE_SOURCE
with ACTIVE_SOURCE when the TV routes to us, MENU_REQUEST with "activated", and
power/deck status. Changes are logged as `cec.on_screen`. Keys still arrive
through rc-cec → evdev (the adapter allows RC passthrough).


The concrete mechanism, because this is where CEC plans usually hand-wave:

- **Ownership**: tvd is the *sole* userspace owner of `/dev/cec0`. At startup
  it claims the Playback-device logical address (the `cec-ctl --playback`
  handshake, done via the CEC ioctls directly) and registers as the follower.
  Nothing else on the box opens the device — that rule prevents the
  duplicate/swallowed-key mess of two followers.
- **Inbound keys**: the kernel's CEC RC-passthrough (`rc-cec`) turns
  `<User Control Pressed>` messages into a standard evdev device; tvd reads it
  with `python-evdev`. Mapping: Select→pause/resume, ◀▶→seek, ▲▼→queue
  prev/next, Back→stop.
- **Key repeat is designed, not endured**: CEC sends pressed/released, the RC
  core synthesizes autorepeat. tvd treats a held ◀▶ as a *scrub*: repeat
  events are coalesced to at most ~4 seeks/s with a growing step (10 s → 30 s
  → 60 s), so holding the key sweeps smoothly instead of firing forty discrete
  ±10 s IPC calls.
- **Outbound** (the reliable half on almost every TV): starting playback sends
  `image-view-on` + `active-source` (TV powers on, switches to the Pi); a
  long-idle timer sends `standby`.
- **Degraded mode, declared**: TVs vary — some brands pass few or no keys
  through. First-light probes it (`cec-ctl --monitor`, press four keys, keep
  what actually arrives). If inbound CEC is dead on this TV, `health.cec`
  says so, the event log records it, and the couch experience is phone-only —
  which is the current stack's baseline, so it is explicitly acceptable.
  Outbound power-on/standby usually still works even then.

## mpv's socket (internal)

tvd ↔ mpv over `/run/tv/mpv.sock`: `loadfile` (with `start=`), properties for
pause/seek/tracks/volume, `sub-add` for live subtitles, `observe_property`
on `time-pos`/`eof-reached` so *marks update by push, not polling*. mpv is
never restarted to change anything — that entire class of the old stack's
pain (VLC relaunch dances, window juggling, MPRIS adoption) is extinct.
