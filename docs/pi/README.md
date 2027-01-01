# The Pi TV — Vision

A television is a place where you say *"put something on"* and something good
comes on. Everything else — indexers, dashboards, request queues, media
managers, transcoding farms — is scar tissue from systems designed for fleets
of users. There is one household, one TV, one screen of state.

## The ideal

**The whole system is: mpv, one small program, and a folder of plain files.**

- **mpv** is the hands. It owns the HDMI output directly (DRM/KMS — no X, no
  Wayland, no desktop), decodes HEVC in hardware, and takes orders over a unix
  socket.
- **`tvd`** is the spine. One process, one small package of code, four verbs:
  *find, fetch, play, remember.* It talks to the open metadata/source APIs
  (Cinemeta, Torrentio), runs its own torrent session (libtorrent, sequential,
  watch-while-fetching), drives mpv, and writes everything it knows to disk as
  readable JSON.
- **The files are the database.** No SQL server, no ORM, no admin UI. `cat`
  answers any question about the system. An append-only event log is its memory.
- **An agent is the brain.** Claude runs on the Pi. The system is built to be
  *legible to an agent*: one status endpoint that returns the whole world, a
  CLI whose every command speaks JSON, code small enough to hold in context and
  patch in place. The phone web page is the everyday remote; the agent is the
  concierge, librarian, and repair crew.

The Pi is not a "media server." It is an **agent's appliance** that happens to
have a TV attached — and it stays >50 % idle, so it remains a general-purpose
computer for anything else.

## What is deliberately absent

Docker. Jellyfin. Sonarr/Radarr/Prowlarr/Bazarr/Jellyseerr/Homarr. A separate
torrent daemon with its own web UI. A display server. A JavaScript build step.
A second machine. Between them these cost ~3 GB of RAM and thousands of lines
of glue in the current stack, and none of them touch the domain.

## The documents

| Doc | What it holds |
|---|---|
| [PI_TV.md](../../PI_TV.md) | The whole system as it runs, from the idea to the details |
| [01-domain.md](01-domain.md) | The four verbs, the entities, the state files |
| [02-stack.md](02-stack.md) | The chosen stack, and the hardware truths that shaped it |
| [03-interfaces.md](03-interfaces.md) | One API, one CLI, one HTML page, the TV remote |
| [04-agent.md](04-agent.md) | The agent as operator: legibility rules and duties |
| [05-first-light.md](05-first-light.md) | Milestones from blank SD card to retiring the laptop |
