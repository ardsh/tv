#!/bin/bash
# Push tvd + page + CLI + mpv config + units to the Pi; restart tvd only if it changed.
# mpv is only restarted when its config or unit changed (it holds the screen).
set -euo pipefail
cd "$(dirname "$0")"
HOST=${1:-tv}
python3 -m compileall -q tvd                    # a typo stops here, not on the TV
rsync -a --checksum --itemize-changes --delete --exclude=__pycache__ tvd "$HOST:/opt/tv/" | tee /tmp/tv-deploy.$$
rsync -a --checksum --itemize-changes index.html setup.html icon.svg tv disk-mount sniff.js CLAUDE.md mpv systemd webapp "$HOST:/opt/tv/" | tee -a /tmp/tv-deploy.$$
ssh "$HOST" 'set -e
  sudo install -m644 /opt/tv/systemd/tv.slice /opt/tv/systemd/mpv.service /opt/tv/systemd/tvd.service /opt/tv/systemd/tvd.socket /opt/tv/systemd/librespot.service /opt/tv/systemd/tv-stick-check.service /etc/systemd/system/
  sudo install -m644 /opt/tv/systemd/tv.tmpfiles /etc/tmpfiles.d/tv.conf
  sudo systemd-tmpfiles --create /etc/tmpfiles.d/tv.conf
  sudo ln -sf /opt/tv/tv /usr/local/bin/tv
  ln -sf /opt/tv/CLAUDE.md /media/tv/CLAUDE.md
  sudo install -m644 /opt/tv/systemd/90-tv-disks.rules /opt/tv/systemd/91-tv-uinput.rules /opt/tv/systemd/92-tv-stick.rules /etc/udev/rules.d/
  sudo install -m644 /opt/tv/systemd/tv-modules.conf /etc/modules-load.d/tv.conf
  sudo install -m644 /opt/tv/systemd/tv-wifi.conf /etc/modprobe.d/tv-wifi.conf      # the Wi-Fi driver: from the next start
  sudo install -m644 /opt/tv/systemd/iwd.conf /etc/iwd/main.conf      # the same: a restart of iwd cuts the line
  sudo install -m644 /opt/tv/systemd/sysctl-tv.conf /etc/sysctl.d/90-tv.conf && sudo sysctl -q -p /etc/sysctl.d/90-tv.conf
  sudo install -d /etc/systemd/zram-generator.conf.d && sudo install -m644 /opt/tv/systemd/zram-tv.conf /etc/systemd/zram-generator.conf.d/tv.conf
  sudo install -d /etc/systemd/logind.conf.d && sudo install -m644 /opt/tv/systemd/logind-tv.conf /etc/systemd/logind.conf.d/tv.conf
  sudo rm -f /etc/systemd/system/mpv.service.d/vt-proto.conf
  ! systemctl is-enabled -q getty@tty1 || sudo systemctl disable -q getty@tty1    # console 1 belongs to mpv
  sudo systemctl mask -q autovt@tty2 getty@tty2    # console 2 belongs to apps: never a login prompt there
  sudo udevadm control --reload
  # apps (YouTube) run in cage: seatd hands it the screen; tvd types into it through uinput
  sudo modprobe uinput && sudo udevadm trigger --name-match=uinput
  id -nG alarm | grep -qw seat || sudo gpasswd -a alarm seat >/dev/null
  sudo systemctl enable -q --now seatd
  # websites (apps with "web" in config): VacuumTube runs webapp/ instead of itself, from a
  # hard-linked copy of it (no extra disk)
  vt=/home/alarm/apps/vacuumtube-2.0.0 ws=/home/alarm/apps/webapp
  if [ -x $vt/vacuumtube ] && [ ! -e $ws ]; then
    cp -al $vt $ws && rm -f $ws/resources/app.asar $ws/resources/app.asar.orig $ws/resources/app-update.yml
    ln -s /opt/tv/webapp $ws/resources/app
  fi
  sudo systemctl daemon-reload
  sudo systemctl enable -q mpv tvd.socket tvd librespot tv-stick-check
  sudo systemctl mask -q systemd-vconsole-setup    # a console font nobody sees
  sudo systemctl start tvd librespot
  [ "$(cat /sys/class/tty/tty0/active)" != tty1 ] || sudo systemctl start mpv    # an app has the screen (console 2)
  # plug-in disks: mount any already in (udev only acts on the next plug-in); it skips
  # the Pi'"'"'s own disk and anything already mounted
  for k in $(lsblk -rno NAME,TRAN | awk '"'"'$2 == "usb" {print $1}'"'"'); do
    for p in $(lsblk -rno NAME "/dev/$k" | tail -n +2); do sudo /opt/tv/disk-mount add "$p" || true; done
  done'
# tvd first: the *new* tvd is the one that sees mpv come back and recovers the session.
# Only when tvd itself changed: the page and CLI are read from disk on every use, and a
# restart can stutter whatever is streaming through tvd right now.
if grep -qE '^[<>c*]\S* +(tvd/|systemd/tvd\.)' /tmp/tv-deploy.$$ || ! ssh "$HOST" systemctl is-active -q tvd; then
  # the phone page's ports stay open meanwhile (tvd.socket), unless they are what changed
  grep -q ' systemd/tvd\.socket$' /tmp/tv-deploy.$$ && ssh "$HOST" 'sudo systemctl stop tvd tvd.socket'
  ssh "$HOST" 'sudo systemctl restart tvd; sleep 2'
else
  echo "tvd unchanged: not restarted"
fi
# Only a changed *file* counts ('<f...'): a directory's new timestamp ('.d..t') isn't a
# config change (2026-10-10 that restarted mpv under a film). And never under someone
# watching: with something playing or paused the restart waits, the new config applies
# the next time mpv starts (or run this again when nothing's on).
if [ "$(ssh "$HOST" cat /sys/class/tty/tty0/active)" != tty1 ]; then
  echo "an app (YouTube) has the screen: mpv left alone (its config applies at its next start)"
elif ! ssh "$HOST" systemctl is-active -q mpv; then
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
