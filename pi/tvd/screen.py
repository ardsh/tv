"""The picture and sound follow the TV, whichever it is and whenever it's turned on."""
import os, re, time

from .base import box, event, run, sudo
from .sound import audio_outputs


DRM = "/sys/class/drm"


def tv_screen():
    """(connector, its EDID, the size the TV prefers) of the connected TV, or None. The kernel
    lists the preferred mode first; with no EDID it lists only small standard ones."""
    def read(path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return b""
    for name in sorted(os.listdir(DRM)) if os.path.isdir(DRM) else []:
        d = f"{DRM}/{name}"
        if "-HDMI-" in name and read(f"{d}/status").strip() == b"connected":
            m = re.match(rb"(\d+)x(\d+)", read(f"{d}/modes"))
            return d, read(f"{d}/edid"), (int(m[1]), int(m[2])) if m else None
    return None


def watch_screen(player, every=5):
    """Background: the picture follows the TV. mpv takes the TV's size only as it starts: started
    before the TV has sent its EDID, or with another TV plugged in since, it stays at the wrong
    one. Then it's restarted (what's on comes back at its place), once per TV and size. The
    sound system too looks for a TV only as it starts: with none then, there's no HDMI output.
    And a film whose TV is gone is paused: it goes on when a person says so (Player.no_tv)."""
    seen, tried, greeted, wrong, wait = None, None, None, 0, min(every, 1)
    while True:
        time.sleep(wait)
        try:
            tv = tv_screen()
            if not tv and player.session.get("state") == "playing":     # off or unplugged, in the middle of a film
                time.sleep(2)                           # not for a blink, as when the TV changes its input
                if not tv_screen():
                    event("screen.gone", key=player.session.get("key"))
                    player.ctl("pause", True)
            if tv and (not tv[1] or tv[1] != seen):     # no EDID yet, or another TV: read it again
                sudo("sh", "-c", f"echo detect > {tv[0]}/status")
                tv = tv_screen()
                seen = tv and tv[1]
                heard = lambda: any(o["kind"] == "tv" for o in audio_outputs())
                if seen and not heard():
                    event("audio.found_late")
                    run("systemctl", "--user", "restart", "wireplumber")
                    for _ in range(10):
                        time.sleep(1)
                        if heard():
                            break
                    if player.mpv.connected.is_set() and player.mpv.get("aid") is False:
                        player.ctl("aud")                    # a film begun meanwhile gave up on sound ("auto" won't bring it back)
            wait = (every if greeted else min(every, 1)) if not tv or tv[1] else min(wait * 2, 60)   # quick until the first picture
            if not tv or not tv[1] or not tv[2] or (box.apps and box.apps.active) or not player.mpv.connected.is_set():
                wrong = 0
                continue
            size = (player.mpv.get("display-width"), player.mpv.get("display-height"))
            wrong = wrong + 1 if size != tv[2] else 0
            if not wrong:
                tried = None
                if greeted != tv[1]:                    # the first picture on this TV: not just black
                    greeted = tv[1]
                    player._idle_hint(60000)
            elif wrong >= 2 and tried != tv[1:]:        # twice: an mpv just starting has no size yet
                tried, wrong = tv[1:], 0
                event("screen.resized", was=size, now=tv[2])
                with player.lock:
                    player._mark_current(flush=True)
                sudo("systemctl", "restart", "mpv")
        except Exception as e:  # noqa: BLE001 — the watcher must outlive one bad read
            event("screen.error", error=f"{type(e).__name__}: {e}")
            wait = 60
