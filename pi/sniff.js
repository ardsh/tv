// sniff.js — find the video a web page plays (run by tvd, under Deno):
//   deno run -A sniff.js <page url> [seconds]
// Opens the page in headless Chromium, presses its Play button (and the player's), closes
// pop-up tabs, and prints one JSON line: {"media", "headers", "frame"} for the first video
// stream the page asks for (an HLS/DASH playlist, else a video file), or {"error"}.
// Nothing is decrypted or worked around: a page whose video is DRM-protected finds nothing.
const [page, secsArg] = Deno.args;
const SECS = Number(secsArg || 45);
const CHROME = Deno.env.get("TV_CHROMIUM") || "/usr/bin/chromium";
const MEDIA = /\.(m3u8|mpd)(\?|#|$)|\/(master|playlist|index)[^/]*\.m3u8|\.(mp4|m4v|webm|mkv)(\?|#|$)/i;
const NOISE = /(googletagmanager|google-analytics|doubleclick|googlesyndication|adservice|\/ads?\/|preroll|vast)/i;

const out = (o) => { console.log(JSON.stringify(o)); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// Memory (2026-10-21: a run filled RAM and swap and took the Pi down): scratch on disk, not
// the RAM-backed /tmp; one renderer for the page and its player frames; a small JS heap; and
// no session bus — with one, Chromium moves itself into a systemd scope of its own, out
// from under the memory cap tvd runs it with.
const SCRATCH = Deno.env.get("TV_SNIFF_DIR") || "/media/tv/state/sniff";
await Deno.mkdir(SCRATCH, { recursive: true });
const dir = await Deno.makeTempDir({ dir: SCRATCH, prefix: "run-" });
const chrome = new Deno.Command(CHROME, {
  args: ["--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check", "--mute-audio",
    "--autoplay-policy=no-user-gesture-required", "--disable-dev-shm-usage",
    "--renderer-process-limit=1", "--disable-site-isolation-trials",
    "--disable-features=site-per-process,IsolateOrigins,Translate,MediaRouter,OptimizationHints,BackForwardCache",
    "--disable-extensions", "--disable-component-update", "--disable-background-networking", "--disable-sync",
    "--js-flags=--max-old-space-size=160", "--disk-cache-size=1", "--media-cache-size=1",
    "--blink-settings=imagesEnabled=false", "--window-size=1280,720", `--user-data-dir=${dir}`,
    "--remote-debugging-port=0", "about:blank"],
  env: { DBUS_SESSION_BUS_ADDRESS: "disabled:", TMPDIR: dir },
  stdout: "null", stderr: "null",
}).spawn();

let done = false;
async function finish(result) {
  if (done) return;
  done = true;
  out(result);
  try { chrome.kill("SIGKILL"); } catch { /* gone */ }
  await chrome.status.catch(() => {});
  await Deno.remove(dir, { recursive: true }).catch(() => {});
  Deno.exit(0);
}
setTimeout(() => finish({ error: "no video found on the page" }), (SECS + 10) * 1000);

// DevTools: Chromium writes the port it picked here
let port;
for (let i = 0; i < 100 && !port; i++) {
  await sleep(150);
  try { port = (await Deno.readTextFile(`${dir}/DevToolsActivePort`)).split("\n")[0]; } catch { /* not yet */ }
}
if (!port) await finish({ error: "the browser didn't start" });
const version = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
const ws = new WebSocket(version.webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));

let id = 0;
const pending = new Map();
function send(method, params = {}, sessionId) {
  return new Promise((resolve) => {
    const n = ++id;
    pending.set(n, resolve);
    ws.send(JSON.stringify({ id: n, method, params, sessionId }));
    setTimeout(() => { if (pending.delete(n)) resolve({}); }, 4000);   // a hung call must not hang us
  });
}
let pageSession = null;
const candidates = [];
const sent = new Map();                 // request id -> the headers it went with (for a video known by its type)
const keep = (h) => {
  const pick = (k) => h[k] || h[k.toLowerCase()];
  return Object.fromEntries([["Referer", pick("Referer")], ["Origin", pick("Origin")], ["User-Agent", pick("User-Agent")]]
    .filter(([, v]) => v));
};
function found(u, frame, headers) {
  if (candidates.some((c) => c.media === u)) return;
  candidates.push({ media: u, frame, headers });
  const best = candidates.find((c) => /\.(m3u8|mpd)/i.test(c.media));
  if (best) setTimeout(() => finish(best), 1500);                        // a moment for a master playlist to show up first
  else setTimeout(() => finish(candidates[0]), 6000);
}
ws.onmessage = async (m) => {
  const d = JSON.parse(m.data);
  if (d.id && pending.has(d.id)) { pending.get(d.id)(d); pending.delete(d.id); return; }
  const sid = d.sessionId;
  if (d.method === "Target.attachedToTarget") {
    const t = d.params.targetInfo, s = d.params.sessionId;
    if (t.type === "page" && pageSession && t.targetId !== pageSession.target) {   // a pop-up: close it
      send("Target.closeTarget", { targetId: t.targetId });
      return;
    }
    await send("Network.enable", {}, s);
    await send("Page.enable", {}, s);
    await send("Target.setAutoAttach", { autoAttach: true, waitForDebuggerOnStart: true, flatten: true }, s);
    await send("Runtime.runIfWaitingForDebugger", {}, s);
  } else if (d.method === "Page.javascriptDialogOpening") {
    send("Page.handleJavaScriptDialog", { accept: false }, sid);
  } else if (d.method === "Network.requestWillBeSent") {
    const r = d.params.request, u = r.url;
    if (!/^https?:/.test(u) || NOISE.test(u)) return;
    sent.set(d.params.requestId, { headers: keep(r.headers || {}), frame: d.params.documentURL });
    if (sent.size > 400) sent.delete(sent.keys().next().value);
    // the path, not the query: bunkr asks glb-apisign…/sign?path=…mp4 for a token first (JSON)
    if (MEDIA.test(new URL(u).pathname)) found(u, d.params.documentURL, keep(r.headers || {}));
  } else if (d.method === "Network.responseReceived") {
    // a video whose address doesn't say so (file hosts: /d/abc, /file/123): known by its type
    const r = d.params.response, mt = (r.mimeType || "").toLowerCase(), was = sent.get(d.params.requestId);
    if (!was || NOISE.test(r.url) || !/^video\/|mpegurl|dash\+xml/.test(mt)) return;
    found(r.url + (/mpegurl/.test(mt) && !/\.m3u8/i.test(r.url) ? "#.m3u8" : ""), was.frame, was.headers);
  }
};

const { result: target } = await send("Target.createTarget", { url: "about:blank" });
const { result: att } = await send("Target.attachToTarget", { targetId: target.targetId, flatten: true });
pageSession = { target: target.targetId, sid: att.sessionId };
await send("Target.setDiscoverTargets", { discover: true });
await send("Network.enable", {}, att.sessionId);
await send("Page.enable", {}, att.sessionId);
await send("Target.setAutoAttach", { autoAttach: true, waitForDebuggerOnStart: true, flatten: true }, att.sessionId);
await send("Page.navigate", { url: page }, att.sessionId);

// Press Play: the site's own button first, then the middle of the player (embedded players
// wait for a click). Pop-ups that opens are closed above.
const CLICK_PLAY = `(() => {
  const b = [...document.querySelectorAll("button, a, [role=button], .play, [class*=play]")]
    .find((e) => e.offsetParent && /^\\s*(▶\\s*)?(play|watch now|watch|start watching)\\s*$/i.test(e.textContent || e.ariaLabel || ""));
  if (b) { b.click(); return true; }
  return false;
})()`;
for (let t = 0; t < SECS && !done; t += 3) {
  await sleep(3000);
  await send("Runtime.evaluate", { expression: CLICK_PLAY }, att.sessionId);
  for (const [x, y] of [[640, 360], [640, 420]]) {
    await send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 }, att.sessionId);
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 }, att.sessionId);
  }
}
await finish(candidates[0] || { error: "no video found on the page" });
