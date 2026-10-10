#!/bin/bash
# Build mpv against ffmpeg-rpi (v4l2-request HEVC hwaccel) into /usr/local. Run as alarm.
set -euxo pipefail
V=v0.41.0
sudo pacman -S --needed --noconfirm git meson ninja gcc pkgconf
# mpv's libraries (luajit, libass, libplacebo, ...): the repo mpv's dependency list. The first
# card had them only because the stock mpv was installed once; a fresh install has none (2026-10-10)
sudo pacman -S --needed --noconfirm --asdeps luajit $(pacman -Si mpv | sed -n 's/^Depends On *: //p' | sed 's/[<>=][^ ]*//g')
rm -rf /tmp/mpv && git clone -q --depth 1 --branch $V https://github.com/mpv-player/mpv /tmp/mpv
cd /tmp/mpv
export PKG_CONFIG_PATH=/usr/lib/ffmpeg-rpi/pkgconfig
meson setup build --prefix=/usr/local --buildtype=release \
  -Dlibmpv=false -Dcplayer=true -Dmanpage-build=disabled -Dhtml-build=disabled \
  -Dx11=disabled -Dwayland=disabled -Dvulkan=disabled -Dsdl2-audio=disabled -Dsdl2-video=disabled \
  -Ddrm=enabled -Dgbm=enabled -Degl=enabled -Degl-drm=enabled \
  -Dalsa=enabled -Dpipewire=disabled -Dpulse=disabled -Djack=disabled -Dopenal=disabled \
  -Dlua=luajit -Djavascript=disabled -Dlibbluray=disabled -Ddvdnav=disabled -Dcdda=disabled \
  -Dvapoursynth=disabled -Drubberband=disabled -Dvaapi=disabled -Dvdpau=disabled
ninja -C build -j3
sudo ninja -C build install
/usr/local/bin/mpv --version | head -3
ldd /usr/local/bin/mpv | grep libavcodec
echo MPV_BUILD_DONE
