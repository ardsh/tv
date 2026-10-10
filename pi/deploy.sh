#!/bin/bash
# Push tvd + page + CLI + mpv config + units to the Pi; restart tvd only if it changed.
# mpv is only restarted when its config or unit changed (it holds the screen).
set -euo pipefail
cd "$(dirname "$0")"
HOST=${1:-tv}
rsync -a --checksum --itemize-changes tvd.py index.html tv CLAUDE.md mpv systemd "$HOST:/opt/tv/" | tee /tmp/tv-deploy.$$
ssh "$HOST" 'set -e
  sudo install -m644 /opt/tv/systemd/tv.slice /opt/tv/systemd/mpv.service /opt/tv/systemd/tvd.service /opt/tv/systemd/librespot.service /etc/systemd/system/
  sudo install -m644 /opt/tv/systemd/tv.tmpfiles /etc/tmpfiles.d/tv.conf
  sudo systemd-tmpfiles --create /etc/tmpfiles.d/tv.conf
  sudo ln -sf /opt/tv/tv /usr/local/bin/tv
  ln -sf /opt/tv/CLAUDE.md /media/tv/CLAUDE.md
  sudo systemctl daemon-reload
  sudo systemctl enable -q --now mpv tvd librespot'
# tvd first: the *new* tvd is the one that sees mpv come back and recovers the session.
# Only when tvd itself changed: the page and CLI are read from disk on every use, and a
# restart can stutter whatever is streaming through tvd right now.
if grep -qE ' (tvd\.py|systemd/tvd\.service)$' /tmp/tv-deploy.$$ || ! ssh "$HOST" systemctl is-active -q tvd; then
  ssh "$HOST" 'sudo systemctl restart tvd; sleep 2'
else
  echo "tvd unchanged: not restarted"
fi
# Only a changed *file* counts ('<f...'): a directory's new timestamp ('.d..t') isn't a
# config change (2026-10-10 that restarted mpv under a film). And never under someone
# watching: with something playing or paused the restart waits, the new config applies
# the next time mpv starts (or run this again when nothing's on).
if ! ssh "$HOST" systemctl is-active -q mpv; then
  ssh "$HOST" 'sudo systemctl restart mpv; sleep 3'
elif grep -qE '^[<>c]f\S* (mpv/|systemd/mpv)' /tmp/tv-deploy.$$; then
  if ssh "$HOST" 'tv status' | grep -qE '"state": "(playing|paused)"'; then
    echo "mpv config changed but something is on: NOT restarting mpv (applies at its next start)"
  else
    ssh "$HOST" 'sudo systemctl restart mpv; sleep 3'
  fi
fi
ssh "$HOST" 'systemctl is-active mpv tvd; tv status | head -c 600; echo'
rm -f /tmp/tv-deploy.$$
