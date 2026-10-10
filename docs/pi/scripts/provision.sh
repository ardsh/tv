#!/bin/sh
# Everything the box needs after milestone 1 (base Arch + iwd + ssh), in order.
# Idempotent: safe to re-run. Run on the Pi as alarm (needs sudo).
# Then: build-mpv.sh (mpv against ffmpeg-rpi), then pi/deploy.sh from the laptop.
set -e

# Box layout (done by hand in milestones 1-2 on the first card; here since the 2026-10-10 reinstall)
sudo usermod -aG video,render,audio,input alarm          # DRM/decoder, ALSA, CEC remote
sudo install -d -o alarm -g alarm /opt/tv /media/tv /media/tv/library /media/tv/state
# kernel + ffmpeg-rpi upgrade only with a hwdec re-probe (02-stack.md)
sudo sed -i 's/^#\?IgnorePkg *=.*/IgnorePkg = linux-rpi linux-rpi-headers ffmpeg-rpi/' /etc/pacman.conf
# the HEVC decoder fails dma-heap allocations with the default 64 MB CMA (02-stack.md); takes effect on reboot
sudo sed -i 's/^dtoverlay=vc4-kms-v3d$/dtoverlay=vc4-kms-v3d,cma-320/' /boot/config.txt

# media + fetch + sound + Bluetooth + Spotify Connect
sudo pacman -S --needed --noconfirm \
  ffmpeg-rpi libtorrent-rasterbar v4l-utils ttf-dejavu alsa-utils socat rsync \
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
# the controller shows up a moment after bluetoothd starts
for i in 1 2 3 4 5 6 7 8 9 10; do bluetoothctl list | grep -q Controller && break; sleep 1; done
bluetoothctl system-alias "Pi TV" >/dev/null

# Wi-Fi: the home 5 GHz network is a bad link from behind the TV (27 kB/s vs
# 2.9 MB/s on 2.4 GHz). WIFI_5G=<ssid> names it; unset skips this step.
f="/var/lib/iwd/${WIFI_5G:-}.psk"
if [ -n "${WIFI_5G:-}" ] && sudo test -f "$f"; then
  sudo grep -q '^AutoConnect=' "$f" && sudo sed -i 's/^AutoConnect=.*/AutoConnect=false/' "$f" \
    || printf '\n[Settings]\nAutoConnect=false\n' | sudo tee -a "$f" >/dev/null
fi
echo "provisioned; now build-mpv.sh, then deploy.sh from the laptop"
