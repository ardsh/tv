# Playback on the laptop (play agent)

The intended shape: browse from the phone, watch on the TV. The laptop is plugged into the
TV over HDMI, so ▶ in the catalog means "open a fullscreen player **here on the laptop**",
not "stream into the phone's browser" (that's ⧉).

A container can't spawn a player on the host session, so `scripts/play-agent.py` runs on the
host as a systemd **user** service on port `7677`; the catalog container reaches it through
`host.docker.internal` (mapped to `host-gateway` in compose, `PLAYER_AGENT_URL`).

## Install

```sh
ln -s ~/web/tv/scripts/play-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now play-agent
systemctl --user status play-agent
```

`WantedBy=default.target` with `Environment=DISPLAY=:0` — it needs the graphical session to
put a window on screen.

## What it does

`POST /play {path, start, item}` — rewrites the container's `/data/...` path to the host's
`/home/ard/...`, terminates any player already running (one screen, one player) and spawns
mpv (`--fs --start=`) if installed, else VLC fullscreen. A background thread polls the
player every 10s — mpv over its JSON IPC unix socket, VLC over the RC interface on
`127.0.0.1:7678` — and POSTs position/duration to the catalog's `/api/progress`, which is
why watching on the TV updates Continue Watching exactly like browser playback does.

Also: `POST /stop`, `POST /redshift-off` (`pkill -x redshift`, wired to the header button),
and `GET /` for status.

## Gotchas

- **VLC + DDP/Atmos:** VLC's native eac3 decoder fails on Dolby Digital Plus / Atmos tracks
  (`too low audio sample frequency (0)` → `failed to create audio output` → instant exit).
  The agent always passes `--codec avcodec`, which decodes them fine. Don't remove it.
- **Port 7677 already in use / `start-limit-hit`:** usually a stray foreground
  `python3 play-agent.py` from debugging. `pkill -f play-agent.py`, then
  `systemctl --user reset-failed play-agent && systemctl --user start play-agent`.
- If the agent is unreachable, the UI toasts and falls back to streaming in the browser —
  so "▶ opened in the browser instead of VLC" means *the agent was down*, not a UI bug.
  Check `systemctl --user is-active play-agent` first.
