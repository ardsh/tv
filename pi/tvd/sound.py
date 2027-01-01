"""Where the sound goes: the TV or a Bluetooth speaker, and how loud."""
import json, re, subprocess, threading, time

from .base import event, run


def audio_outputs():
    """PipeWire sinks, named for a person: the TV's HDMI, or the speaker's own name."""
    dump = json.loads(run("pw-dump") or "[]")
    default = None
    for o in dump:
        if o.get("type", "").endswith("Metadata"):
            for m in o.get("metadata") or []:
                if m.get("key") == "default.audio.sink":
                    default = (m.get("value") or {}).get("name")
    outs = []
    for o in dump:
        props = (o.get("info") or {}).get("props") or {}
        if props.get("media.class") != "Audio/Sink":
            continue
        bt = props.get("node.name", "").startswith("bluez_")
        outs.append({"id": o["id"], "node": props.get("node.name"), "kind": "bluetooth" if bt else "tv",
                     "name": props.get("node.description") if bt else "TV",
                     "default": props.get("node.name") == default})
    return outs


def bluetooth_devices():
    def macs(which):
        return dict(re.findall(r"Device ([0-9A-F:]{17}) (.+)", run("bluetoothctl", "devices", which)))
    paired, connected = macs("Paired"), macs("Connected")
    return [{"mac": m, "name": n, "connected": m in connected} for m, n in paired.items()]


def sink_volume(step=None, mute=False):
    """Volume of wherever the sound goes (for a Bluetooth speaker this is the
    speaker's own volume). Returns (name, percent, muted)."""
    if mute:
        run("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle")
    elif step:
        run("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{abs(step)}%{'+' if step > 0 else '-'}")
        if step > 0:                   # louder means: to be heard
            run("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0")
    out = run("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@")
    m = re.search(r"Volume: ([\d.]+)", out)
    name = next((o["name"] for o in audio_outputs() if o["default"]), "Sound")
    return name, round(float(m[1]) * 100) if m else None, "MUTED" in out


def set_sink_volume(percent):
    run("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{max(0, min(100, int(percent))) / 100:.2f}")
    run("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0")
    return sink_volume()


def volume_view(sink):
    name, pct, muted = sink
    return {"output": name, "percent": pct, "muted": muted}


def toggle_output():
    """TV <-> the connected Bluetooth speaker."""
    outs = audio_outputs()
    cur = next((o for o in outs if o["default"]), None)
    other = next((o for o in outs if o is not cur and o["kind"] != (cur or {}).get("kind")), None)
    if other:
        set_output(other["id"])
    return other["name"] if other else (cur or {}).get("name", "TV")


def set_output(out_id):
    if not any(o["id"] == int(out_id) for o in audio_outputs()):
        raise FileNotFoundError(f"no audio output {out_id}")
    run("wpctl", "set-default", str(int(out_id)))
    event("audio.output", output=int(out_id))
    return {"ok": True, "outputs": audio_outputs()}


ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x01|\x02")


class Bluetooth:
    """Scan, then let a person pick. bluetoothctl is driven as one interactive
    session (agent + scan in the same process): its one-shot `scan on` loses the
    agent, and the buds/speakers we want often advertise no audio class until they
    are paired, so filtering for audio up front hides exactly them (2026-10-10)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"scanning": False, "found": {}, "pairing": None, "result": None}

    def _session(self, commands, seconds, on_line=None):
        proc = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        lines = []

        def reader():
            for raw in proc.stdout:
                line = ANSI.sub("", raw).strip()
                lines.append(line)
                if on_line:
                    on_line(line)
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        try:
            for cmd, wait in commands:
                proc.stdin.write(cmd + "\n")
                proc.stdin.flush()
                time.sleep(wait)
            end = time.time() + seconds
            while time.time() < end and proc.poll() is None:
                time.sleep(0.5)
            proc.stdin.write("quit\n")
            proc.stdin.flush()
            proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
        return lines

    def scan(self, seconds=20):
        with self.lock:
            if self.state["scanning"] or self.state["pairing"]:
                return {"ok": False, "error": "busy"}
            self.state.update(scanning=True, found={}, result=None)
        paired = {d["mac"] for d in bluetooth_devices()}

        def poll():
            """bluetoothctl only prints [NEW] lines on a terminal; its device list is
            the reliable view, so read that while discovery runs."""
            for mac, name in re.findall(r"Device ([0-9A-F:]{17}) (.+)", run("bluetoothctl", "devices")):
                if mac in paired or re.fullmatch(r"[0-9A-F]{2}([-:][0-9A-F]{2}){5}", name.strip()):
                    continue                    # paired already, or no name yet (an address isn't a name)
                self.state["found"].setdefault(mac, {"mac": mac})["name"] = name.strip()

        def go():
            try:
                done = threading.Event()

                def poller():
                    while not done.is_set():
                        poll()
                        done.wait(2)
                threading.Thread(target=poller, daemon=True).start()
                self._session([("power on", 0.5), ("agent NoInputNoOutput", 0.3), ("default-agent", 0.3),
                               ("scan on", 0.5)], seconds)
                done.set()
                poll()
                for mac, d in list(self.state["found"].items()):    # audio first in the list
                    info = run("bluetoothctl", "info", mac)
                    d["audio"] = bool(re.search(r"Icon: audio|Audio Sink|Handsfree|Headset", info))
                event("bluetooth.scanned", found=len(self.state["found"]),
                      names=[d.get("name") for d in self.state["found"].values()])
            finally:
                self.state["scanning"] = False
        threading.Thread(target=go, daemon=True).start()
        return {"ok": True, "scanning": seconds}

    def pair(self, mac):
        if not re.fullmatch(r"[0-9A-F:]{17}", mac or ""):
            raise ValueError("bad mac")
        with self.lock:
            if self.state["pairing"]:
                return {"ok": False, "error": "already pairing"}
            self.state.update(pairing=mac, result=None)
        name = (self.state["found"].get(mac) or {}).get("name", mac)

        def go():
            try:
                out = "\n".join(self._session([("agent NoInputNoOutput", 0.3), ("default-agent", 0.3),
                                               ("scan on", 2), (f"pair {mac}", 12), (f"trust {mac}", 1),
                                               (f"connect {mac}", 8), ("scan off", 0.3)], 0))
                ok = bool(re.search(r"Connection successful|Connected: yes", out))
                paired = bool(re.search(r"Pairing successful|Paired: yes|AlreadyExists", out))
                self.state["result"] = {"mac": mac, "name": name, "ok": ok, "paired": paired}
                event("bluetooth.paired" if ok else "bluetooth.pair_failed", mac=mac, name=name,
                      paired=paired, tail=None if ok else out[-400:])
            finally:
                self.state["pairing"] = None
        threading.Thread(target=go, daemon=True).start()
        return {"ok": True, "pairing": mac}

    def view(self):
        found = sorted((d for d in self.state["found"].values() if d.get("name")),
                       key=lambda d: (not d.get("audio"), d["name"].lower()))
        return {"scanning": self.state["scanning"], "pairing": self.state["pairing"],
                "found": found, "result": self.state["result"]}


BT = Bluetooth()


def bt_connect(mac, on=True):
    if not re.fullmatch(r"[0-9A-F:]{17}", mac or ""):
        raise ValueError("bad mac")
    out = run("bluetoothctl", "connect" if on else "disconnect", mac, timeout=30)
    ok = bool(re.search(r"successful", out, re.I))
    event("bluetooth.connect" if on else "bluetooth.disconnect", mac=mac, ok=ok)
    return {"ok": ok, "output": out[-200:] if not ok else None, "outputs": audio_outputs()}
