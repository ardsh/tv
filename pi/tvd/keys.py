"""The remote's keys and the numbers Linux has for them."""
import struct



# rc-cec keymap names -> evdev codes (linux/input-event-codes.h). Census 2026-10-08:
# the Samsung remote passes arrows, OK, back, play, pause, stop, rewind, fast-forward.
KEYS = {103: "up", 108: "down", 105: "left", 106: "right", 352: "ok", 28: "ok",
        158: "back", 174: "back", 1: "back",
        207: "play", 200: "play", 119: "pause", 201: "pause", 164: "playpause",
        128: "stop", 166: "stop", 168: "rewind", 208: "fastforward",
        163: "next", 165: "prev", 115: "volup", 114: "voldown", 113: "mute",
        # census 2026-10-10: the TV keeps volume/mute/channel for itself, but passes these
        398: "red", 399: "green", 400: "yellow", 401: "blue",
        **{512 + n: str(n) for n in range(10)}}


EV_KEY = 1
EVENT = struct.Struct("llHHi")       # struct input_event on 64-bit
#
# Other programs on the screen: YouTube first (VacuumTube, the TV app with its ad blocker).
# mpv stays the default and never stops. It owns console 1; an app runs in cage (a one-window
# Wayland compositor; seatd hands it the screen) on console 2, and the screen is switched with
# chvt (< 0.1 s; both let go of the display when switched away and take it back on return).
# One app at a time, kept running in the background after you leave it (instant to come back
# to), closed after 30 min unused or at once when memory runs short. A film playing when an
# app opens is unloaded at its place (~90 MB) and comes back paused there. tvd keeps the
# remote: while an app is on screen it grabs the CEC key device and types into the app
# through a virtual keyboard. 5, or Back on the app's home screen, goes back to Pi TV.

UI_SET_EVBIT, UI_SET_KEYBIT, UI_DEV_CREATE, UI_DEV_DESTROY = 0x40045564, 0x40045565, 0x5501, 0x5502
EVIOCGRAB = 0x40044590
EV_SYN = 0
KEY_ESC, KEY_ENTER, KEY_PLAYPAUSE, KEY_REWIND, KEY_FASTFORWARD = 1, 28, 164, 168, 208
# remote key -> keyboard key. ⏸ alone does nothing in YouTube's TV app, ▶ toggles: both send
# play/pause. OK arrives as KEY_OK, which browsers ignore (2026-10-26: OK did nothing).
APP_KEYS = {"up": 103, "down": 108, "left": 105, "right": 106, "ok": KEY_ENTER, "back": KEY_ESC,
            "play": KEY_PLAYPAUSE, "pause": KEY_PLAYPAUSE, "rewind": KEY_REWIND, "fastforward": KEY_FASTFORWARD,
            **{str(n): 2 + (n - 1) % 10 for n in range(10)}}
