"""The Pi's own Wi-Fi, for giving it yours from a phone: where the Pi knows no Wi-Fi, no phone can reach its page.

It has one radio: with its own Wi-Fi on it can neither look for others nor join one. So it looks first, and every move
ends the one before; `stage` says where it is, and whoever changes it from None or "on" has the radio until it's
back at one of these. The phone is sent to the setup page (setup.html): any name it asks for is this address."""
import re, secrets, socket, threading, time

from .base import box, event, live, read_json, write_json
from .network import iwctl, iwd_save, NET, OWN_IP, OWN_NAME, wifi_join, wifi_networks, wifi_scan, wifi_wanted


MAC = "/sys/class/net/wlan0/address"


class Hotspot:
    AFTER, AGAIN = 5, 120          # seconds: without Wi-Fi until we do something; until we look for the known ones again
    TRIES = 5                      # of a known one in range, before ours comes on

    def __init__(self):
        self.lock = threading.Lock()
        self.stage = None          # None (not on) | starting | on | looking | joining
        self.networks, self.target, self.error = [], "", ""
        self.met = False           # a phone has asked us something
        self.lost = None           # since when the black screen has been without Wi-Fi
        self.doing = "", 0, 1      # what we wait for, since when, about how many seconds it takes
        self.alone = False         # no Wi-Fi to be had here (a holiday): ours stays, for the remote and the library
        self.asked = 0             # when the setup page last asked for something: don't take the Wi-Fi away from it
        self.name = self.password = ""

    def _take(self, stage, *when):
        with self.lock:
            if self.stage not in when:
                return False
            self.stage = stage
        live.changed()
        return True

    def _rest(self, stage):
        self.stage, self.asked, self.lost = stage, time.monotonic(), None
        live.changed()

    def _do(self, what, secs, since=None):
        self.doing = what, since or time.monotonic(), secs
        live.changed()

    # -- the radio

    def _ours(self, look=False, wanted=False):
        """Ours comes on. look: see who's in range first. Not wanted by anybody: only if we still have no other."""
        try:
            on = self._start(look, wanted)
        except Exception as e:  # noqa: BLE001 — whatever it was, the radio must not stay taken
            on = False
            event("net.error", error=f"{type(e).__name__}: {e}")
        event("hotspot.on" if on else "hotspot.not_on", networks=len(self.networks), error=self.error)
        if not on and not NET.get("addr"):
            self._theirs()
        self._rest("on" if on else None)

    def _start(self, look, wanted):
        """Our Wi-Fi on, with what was in range just before. Its name is a router's, like any other on the street;
        name and password (state/hotspot.json) stay the same: a phone that was here once comes back by itself."""
        if not self.password:
            with open(MAC) as f:
                self.name = "WLAN-" + f.read().strip().replace(":", "")[-6:].upper()
            self.password = read_json("hotspot.json", {}).get("password") or "".join(
                secrets.choice("bdfgklmnprstvz") + secrets.choice("aeiou") for _ in range(7))     # easy to read and type
            write_json("hotspot.json", {"password": self.password})
        self._do("Starting a Wi-Fi for your phone…", 7 if look else 3)
        if look:
            wifi_scan()
        self.networks = [n for n in wifi_networks() if n["kind"] != "8021x"] or self.networks
        # HT (802.11n): with it the Pi's chip refuses on 2.4 GHz (START_AP failed: -22). Only CCMP: phones warn of older ciphers
        iwd_save(f"ap/{self.name}.ap", f"[General]\nDisableHT=true\n\n"
                                       f"[Security]\nPassphrase={self.password}\nPairwiseCiphers=CCMP\nGroupCipher=CCMP\n\n"
                                       f"[IPv4]\nAddress={OWN_IP}\nNetmask=255.255.255.0\nDNSList={OWN_IP}\n")
        if NET.get("addr") and not wanted:
            return False                         # it came after all
        iwctl("device", "wlan0", "set-property", "Mode", "ap")
        iwctl("ap", "wlan0", "start-profile", self.name)
        return bool(re.search(r"Started\s+yes", iwctl("ap", "wlan0", "show")))

    def _theirs(self):
        """Back to joining others: iwd takes a known one by itself."""
        iwctl("ap", "wlan0", "stop")
        iwctl("device", "wlan0", "set-property", "Mode", "station")

    def _known(self):
        """Onto a saved one in range, the last one first. The chip's first tries after a start often fail, and by itself iwd
        pauses after each: we ask again at once. None in range: no reason to wait."""
        since, last = self.lost or time.monotonic(), read_json("net.json", {}).get("wifi")
        looks = 0
        for _ in range(4):                       # one look may miss one, and sees nothing at all while the chip starts
            self._do(f"Looking for {last}…" if last else "Looking for Wi-Fi…", 20, since)
            wifi_scan()
            nets = wifi_networks()
            looks += bool(nets)
            known = sorted((n for n in nets if n["known"] and wifi_wanted(n["name"])), key=lambda n: (n["name"] != last, -n["signal"]))
            if known or looks == 2 or NET.get("addr"):
                break
        for n in known:
            say = lambda i, name=n["name"]: self._do(f"Joining {name}…" + (f" It didn't let the TV in: try {i} of {self.TRIES}" if i > 1 else ""), 20, since)
            if NET.get("addr") or wifi_join(n["name"], tries=self.TRIES, told=say):
                event("hotspot.not_needed", network=n["name"])
                return True
        if known:
            self.error = f"Couldn't join {known[0]['name']}."
        return bool(NET.get("addr"))

    # -- what people do

    def begin(self, why):
        if self._take("starting", None):
            self.error, self.alone, self.met = "", False, False
            event("hotspot.start", why=why)
            if why == "menu":
                self._ours(look=True, wanted=True)
            else:
                self._rest(None) if self._known() else self._ours()

    def end(self):
        if self._take("looking", "on"):
            self._theirs()
            self._known()
            self._rest(None)

    def stay(self, alone):
        """Just the remote, without any Wi-Fi: "/" is the remote for every phone that joins. Or setting up after all."""
        if alone != self.alone:
            self.alone, self.error = alone, ""
            event("hotspot.alone", on=alone)

    def join(self, name, password):
        """From the setup page. Answers at once: the phone is about to lose us."""
        if not name or len(name.encode()) > 32:
            raise ValueError("which Wi-Fi?")
        if password and not 8 <= len(password) <= 63:
            raise ValueError("a Wi-Fi password has 8 to 63 characters")
        if not self._take("joining", "on"):
            raise ValueError("the TV is busy with its Wi-Fi: try again in a moment")
        self.target = name
        self._do(f"Joining {name}…", 15)
        threading.Thread(target=self._join, args=(name, password), daemon=True, name="wifi-join").start()

    def _join(self, name, password):
        time.sleep(1.5)                          # the answer gets to the phone first
        try:
            self._theirs()
            ok = wifi_join(name, password)
        except Exception as e:  # noqa: BLE001 — whatever it was, a phone must be able to come back
            ok = False
            event("net.error", error=f"{type(e).__name__}: {e}")
        event("hotspot.joined" if ok else "hotspot.not_joined", network=name)
        if ok:
            self._rest(None)
            box.player.say(f"On the Wi-Fi {name} now", 10000)
        else:
            self.error = f"Couldn't join {name}" + (": is the password right?" if password else ".")
            self._ours()

    # -- what it does by itself

    def _free(self):
        """Nobody is watching, or busy in the menu: the radio may be taken."""
        return (box.player.session.get("state") not in ("playing", "paused") and not (box.menu and box.menu.is_open)
                and not (box.apps and box.apps.active))

    def watch(self):
        """Background: our Wi-Fi comes on when the black screen has been without any for a moment and no known one can be
        joined. The router may
        only have been slower than us (a power cut): every few minutes we look for the known ones."""
        threading.Thread(target=names, daemon=True, name="hotspot-dns").start()
        if re.search(r"Mode\s+ap\b", iwctl("device", "wlan0", "show")):
            self._theirs()                       # left on by a tvd that was restarted
        while True:
            time.sleep(1)
            try:
                t = time.monotonic()
                if self.stage == "on":
                    if t - self.asked > self.AGAIN and not self.alone and self._free() and wifi_networks(False) \
                            and self._take("looking", "on"):
                        self._theirs()
                        self._rest(None) if self._known() else self._ours()
                elif self.stage is None:
                    if NET.get("addr") or not self._free():
                        self.lost = None
                    elif not self.lost:
                        self.lost, last = t, read_json("net.json", {}).get("wifi")
                        self._do(f"Joining {last}…" if last else "Looking for Wi-Fi…", 20)
                    elif t - self.lost >= self.AFTER:
                        self.begin("no Wi-Fi")
            except Exception as e:  # noqa: BLE001 — the watcher must outlive a bad iwctl
                event("net.error", error=f"{type(e).__name__}: {e}")
                time.sleep(10)

    # -- what it shows

    def view(self):
        """For the setup page, which asks every 2 s while it's open."""
        self.asked = time.monotonic()
        return {"stage": self.stage, "networks": self.networks, "target": self.target, "error": self.error}

    def sign(self):
        """For the TV, while there's no Wi-Fi: (a heading, the QR codes: what each says, and the lines below it, how far we
        are: 0 to 1, or None)."""
        if self.stage == "on":
            return (f"{self.error} Set it up with your phone" if self.error else
                    "No Wi-Fi: your phone is still the remote" if self.alone else "No Wi-Fi yet: give the TV yours, or use it without",
                    ((f"WIFI:T:WPA;S:{self.name};P:{self.password};;",
                      "1. Scan this with your phone, and join", "2. Tap “Sign in to Wi-Fi” on the phone",
                      f"No such message? Open the phone's Wi-Fi settings and tap {self.name}",
                      f"Password: {self.password}   ·   the page, with mobile data off: {OWN_NAME}"),), None)
        if self.stage or self.lost and time.monotonic() - self.lost > 2:     # not at every start: it's mostly there by then
            what, since, secs = self.doing
            return what, (), min(1, (time.monotonic() - since) / secs)

    def asks(self, what, **more):
        """For the log: what the first phone wanted first, and every time the page is opened."""
        if more or not self.met:
            self.met = True
            event("hotspot.phone", asks=what, **more)


def name_answer(q):
    """The DNS answer to question q: whatever the name, it's us (an IPv4 address; we have no others)."""
    end = 12
    while q[end]:
        end += q[end] + 1
    v4 = q[end + 1:end + 3] == b"\0\1"
    return (q[:2] + b"\x81\x80\0\1" + (b"\0\1" if v4 else b"\0\0") + b"\0\0\0\0" + q[12:end + 5]
            + (b"\xc0\x0c\0\1\0\1\0\0\0\1\0\4" + socket.inet_aton(OWN_IP) if v4 else b""))


def names(addr=(OWN_IP, 53)):
    """Background: the phone looks for the internet, finds us, and opens our page by itself ("sign in to this Wi-Fi").
    Only on our own Wi-Fi's address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.IPPROTO_IP, 15, 1)   # IP_FREEBIND: the address is there only while our Wi-Fi is on
        try:
            s.bind(addr)
        except OSError as e:                     # the page is still there, by its number
            return event("hotspot.no_dns", error=str(e))
        while True:
            try:
                q, who = s.recvfrom(1500)
                s.sendto(name_answer(q), who)
                if box.hotspot:
                    box.hotspot.asks(b".".join(re.findall(rb"[\w-]+", q[12:-4])).decode())
            except (OSError, IndexError):        # not a question, or the phone has gone
                pass
