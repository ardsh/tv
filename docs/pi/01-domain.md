# Domain

Strip the current stack to what it actually does for a person on a couch and
four verbs remain. Everything `tvd` implements is one of these; anything that
is none of these does not get built.

## The verbs

### find — "what is there?"
Browse shelves and search titles (Cinemeta and any Stremio catalog addon —
they're just HTTP+JSON). For a chosen title, list concrete sources
(a Stremio *stream* addon: infohash + file index + quality + size + seeders —
Torrentio by default, but the protocol is the interface: any stream addon in
`addons.json` works, a pasted magnet always works, and the library needs no
addon at all, so no third party is a single point of failure for the verb).
Score them with the house taste: codec preference **keyed to what the box
proved it can hardware-decode** (`hwdec` capability flag, set by first-light
measurement — HEVC-first *only* if the HEVC block is actually reachable;
on a software-only box the cheap codec is x264 and the preference inverts),
1080p-class sizes (this board doesn't do 4K — down-ranked outright), live
seeders. The verb returns a short ranked list; a human or agent picks one.
*Nothing is ever fetched without an explicit pick* — this is the current
system's best property and it is preserved.

### fetch — "get it, front-first"
Add the magnet to the built-in torrent session with sequential pieces and
first/last-piece priority; deprioritize every file except the chosen one.
A fetch becomes **playable** the moment its first ~5 % is contiguous. Watching
and fetching are the same evening, not two.

On completion, the file is hardlinked into the library under its real name
(we know exactly what it is — we recorded the identity at grab time; no
release-name parsing, no "importer"). Seeding continues from the original path.

Two policies stated so nobody discovers them the hard way:

- **Delete means delete.** Removing an item stops the seed, removes the fetch
  data, *and* unlinks the library name — space is actually freed (a hardlinked
  file with a live seed twin frees nothing otherwise). A separate *forget*
  keeps the bytes and only drops the bookkeeping.
- **Fastresume is state.** libtorrent resume blobs are persisted per fetch
  (written every ~5 minutes per active torrent, on pause/completion/removal,
  and flushed on shutdown). Without them every tvd restart re-hashes every
  active torrent from the USB drive — minutes of I/O; with them a restart
  costs seconds. Since tvd hosts the session in-process, this is what keeps
  "restart tvd to ship a patch" a cheap, everyday act.

### play — "on the TV, now"
Hand mpv a path (or a still-fetching file, or a YouTube URL via yt-dlp) over
its IPC socket. mpv resumes from the remembered position, picks up sibling
`.srt` files, decodes HEVC in silicon, and paints straight onto the HDMI
output. Queue = the following episodes. Pause, seek, tracks, volume, next —
all IPC one-liners. Subtitles found later attach live (`sub-add`), no restart.

### remember — "where was I?"
Playback position is tracked in memory (mpv pushes it over the socket) and
**flushed to disk on pause, seek, stop, track-change, end-of-file, and every
30 s while playing** — call it ~120 one-kilobyte writes per movie, which no
storage medium notices, while a crash costs at most half a minute of position.
This single file powers Continue Watching on every surface — TV and phone see
the same truth. Every meaningful occurrence (found, fetched, played, finished,
deleted) is appended to an event log that never lies and never forgets.

## The entities

```
Title    imdb id, name, movie|series, poster, rating
Episode  title + SxxEyy (+ name, air date)
Source   infohash, fileIdx, quality, codec, size, seeders   (ephemeral, from find)
Fetch    infohash → identity(Title/Episode), progress, contiguous-buffer, state
Item     something playable: a library file | a live fetch | a URL
Session  what's on the TV: item, position, queue
Mark     remembered position/finished for one Item key
```

Item keys are the same scheme the current stack proved out:
`tt123` (movie) · `tt123:3:7` (episode) · `file:<relative path>` (anything else).

## The files (the database)

```
/media/tv/
  library/                 # kept media, human names (Movies/…, TV/…)
  fetch/<infohash>/        # live torrent data (hardlink source)
  state/
    marks.json             # key → {position, duration, finished, updatedAt}
    fetches.json           # infohash → identity + why we grabbed it
    session.json           # now playing + queue (survives restarts)
    addons.json            # catalog + stream addon URLs
    last-sources.json      # the most recent ranked sources list (numbered —
                           #   what `tv grab 2` resolves against)
    config.json            # capability flags (hwdec), keys (OpenSubtitles), knobs
    events.ndjson          # append-only history of everything
    resume/<infohash>.fastresume   # libtorrent resume blobs (binary — the one
                           #   non-JSON tenant, kept because re-hashing is worse)
```

Rules: every file is small, pretty-printed, atomically written
(temp + rename), and owned by `tvd` alone. Anyone — human with `cat`, agent
with `Read` — can understand the entire system state in under a minute.
That property is a feature with the same priority as playback itself.
