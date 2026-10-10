#!/bin/sh
# Everything the box needs after milestone 1 (base Arch + iwd + ssh), in order.
# Idempotent: safe to re-run. Run on the Pi as alarm (needs sudo).
# Then: build-mpv.sh (mpv against ffmpeg-rpi), then pi/deploy.sh from the laptop.
set -e

# media + fetch + sound + Bluetooth + Spotify Connect
sudo pacman -S --needed --noconfirm \
  ffmpeg-rpi libtorrent-rasterbar v4l-utils ttf-dejavu alsa-utils socat \
  pipewire wireplumber pipewire-alsa alsa-ucm-conf bluez bluez-utils librespot

# yt-dlp from upstream (the repo build lags; YouTube breaks old versions within
# weeks) + deno, which YouTube extraction now needs (not packaged for aarch64)
sudo curl -sL -o /usr/local/bin/yt-dlp https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp
sudo chmod 755 /usr/local/bin/yt-dlp
tmp=$(mktemp -d)
curl -sL -o "$tmp/deno.zip" https://github.com/denoland/deno/releases/latest/download/deno-aarch64-unknown-linux-gnu.zip
python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extract('deno', sys.argv[2])" "$tmp/deno.zip" "$tmp"
sudo install -m755 "$tmp/deno" /usr/local/bin/deno
rm -rf "$tmp"

# PipeWire is the household mixer (mpv, Spotify -> TV HDMI or a Bluetooth speaker).
# It runs as alarm's user session, kept alive by lingering.
sudo loginctl enable-linger alarm
systemctl --user enable --now pipewire.socket pipewire.service wireplumber.service
sleep 3
wpctl set-volume @DEFAULT_AUDIO_SINK@ 1.0 || true     # PipeWire starts sinks at 40 %

# WirePlumber only enables Bluetooth audio for a user "at the seat"; a headless box
# never has one, so the speaker pairs but can't connect (br-connection-unknown).
mkdir -p ~/.config/wireplumber/wireplumber.conf.d
cat > ~/.config/wireplumber/wireplumber.conf.d/80-headless-bluetooth.conf <<'CONF'
wireplumber.profiles = {
  main = {
    monitor.bluez.seat-monitoring = disabled
  }
}
CONF
systemctl --user restart wireplumber

sudo systemctl enable --now bluetooth
bluetoothctl system-alias "Pi TV" >/dev/null

# Wi-Fi: the home 5 GHz network is a bad link from behind the TV (27 kB/s vs
# 2.9 MB/s on 2.4 GHz). WIFI_5G=<ssid> names it; unset skips this step.
f="/var/lib/iwd/${WIFI_5G:-}.psk"
if [ -n "${WIFI_5G:-}" ] && sudo test -f "$f"; then
  sudo grep -q '^AutoConnect=' "$f" && sudo sed -i 's/^AutoConnect=.*/AutoConnect=false/' "$f" \
    || printf '\n[Settings]\nAutoConnect=false\n' | sudo tee -a "$f" >/dev/null
fi
echo "provisioned; now build-mpv.sh, then deploy.sh from the laptop"
