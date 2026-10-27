// WebApp, the TV's web app (2026-10-27): one site full screen in cage, the remote driving it through
// tvd (uinput keys + DevTools). Runs on VacuumTube's Electron: ~/apps/webapp is a hard-linked
// copy of it whose resources/app is this folder (deploy.sh). Nothing site-specific lives here:
//   --start-url=URL  --name=ID (its own profile)  --allow=a.com,b.com  --block=ads.com,... (extra)
//   --zoom=1.5 (pages read from the sofa; 1.5 lays a 1920 screen out like the TV's own 1280)
//   --ua=mobile|desktop|<string>: mobile gets most sites' phone version — far less page, script
//   and ads than the desktop one, big tiles (2026-10-27, asked: "should be a lot more lightweight")
const { app, BrowserWindow, session, net } = require('electron')
const fs = require('fs')
const path = require('path')

const arg = (n) => (process.argv.find((a) => a.startsWith(`--${n}=`)) || '').slice(n.length + 3)
const start = arg('start-url')
const list = (s) => s.split(',').map((d) => d.trim()).filter(Boolean)
const allow = list(arg('allow') || new URL(start).hostname.replace(/^www\./, ''))
const block = list(arg('block'))
const zoom = Number(arg('zoom')) || 1.5
const within = (host, domains) => domains.some((d) => host === d || host.endsWith('.' + d))
const hostOf = (url) => { try { return new URL(url).hostname } catch { return '' } }

app.setPath('userData', path.join(app.getPath('appData'), `webapp-${arg('name') || 'site'}`))
const chrome = (process.versions.chrome || '152.0.0.0').split('.')[0] + '.0.0.0'
const UAS = {
  desktop: `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${chrome} Safari/537.36`,
  mobile: `Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${chrome} Mobile Safari/537.36`,
}
app.userAgentFallback = UAS[arg('ua') || 'desktop'] || arg('ua')
app.commandLine.appendSwitch('enable-spatial-navigation')      // arrows move between links, OK opens
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required')
app.commandLine.appendSwitch('disable-features', 'WaylandWpColorManagerV1')   // washed-out colours (VacuumTube)

// Ad blocking like uBlock Origin (asked 2026-10-27: "efficient and effective"): Ghostery's engine
// with EasyList, EasyPrivacy and uBlock's own filters — network blocking, ad elements hidden,
// scriptlets, and an ad *video* answered with blank media (a pre-roll that just failed left the
// player "loading" for ever). Prebuilt and cached (weekly refresh); --block adds hosts of our own.
const { ElectronBlocker } = require('@ghostery/adblocker-electron')
const engineFile = path.join(app.getPath('appData'), 'webapp-adblock.bin')   // shared by all sites
const startBlocker = async (ses) => {
  try {
    if (Date.now() - fs.statSync(engineFile).mtimeMs > 7 * 864e5) fs.unlinkSync(engineFile)
  } catch {}
  try {
    const blocker = await ElectronBlocker.fromPrebuiltAdsAndTracking(net.fetch, {
      path: engineFile, read: fs.promises.readFile, write: fs.promises.writeFile })
    if (block.length) blocker.updateFromDiff({ added: block.map((d) => `||${d}^`) })
    blocker.enableBlockingInSession(ses)
  } catch (e) {                                                 // offline, no cache yet: no blocking
    console.error('adblock unavailable:', e.message)
  }
}

// Site scripts (asked 2026-10-27): sites/<domain>.css and .js for a page on that domain or a
// subdomain of it, the .js after sites/_tv.js (its helpers). Read on every page load, so a deploy
// and a reload apply a change without restarting the app.
const SITES = path.join(__dirname, 'sites')
const siteFiles = (host, ext) => {
  try {
    return fs.readdirSync(SITES).filter((f) => f.endsWith(ext) && !f.startsWith('_'))
      .filter((f) => within(host, [f.slice(0, -ext.length)])).map((f) => fs.readFileSync(path.join(SITES, f), 'utf8'))
  } catch { return [] }
}
const injectSite = (wc) => {
  const host = hostOf(wc.getURL())
  siteFiles(host, '.css').forEach((css) => wc.insertCSS(css).catch(() => {}))
  const js = siteFiles(host, '.js')
  if (!js.length) return
  const helpers = fs.readFileSync(path.join(SITES, '_tv.js'), 'utf8')
  js.forEach((code) => wc.executeJavaScript(`${helpers}\n;(() => {\n${code}\n})()`).catch((e) => console.error('site script:', e.message)))
}

// Where it was: a site closed (memory, or another app opened) reopens on its last page.
const lastFile = path.join(app.getPath('userData'), 'last-url')
const lastUrl = () => {
  try {
    const u = fs.readFileSync(lastFile, 'utf8').trim()
    return within(hostOf(u), allow) ? u : start
  } catch { return start }
}

// In every page: a full-screen video that ends leaves full screen, and the main video (half the
// screen wide or more) asks for full screen the first time it plays — however it was started
// (asked 2026-10-27). Only the shell may grant it (a page needs a fresh click), hence the message;
// left with D or Back, that video stays out.
const PAGE_JS = `(() => {
  if (window.__tvShell) return; window.__tvShell = 1
  document.addEventListener('ended', () => { if (document.fullscreenElement) document.exitFullscreen() }, true)
  document.addEventListener('playing', (e) => {
    const v = e.target
    if (v.tagName !== 'VIDEO' || v.__tvFs || document.fullscreenElement || v.offsetWidth < innerWidth * 0.5) return
    v.__tvFs = 1
    console.log('__tv:fullscreen')
  }, true)
})()`
const FULLSCREEN_JS = `(() => {
  const v = [...document.querySelectorAll('video')].find((v) => !v.paused && v.offsetWidth >= innerWidth * 0.5)
  if (v && !document.fullscreenElement) v.requestFullscreen()
})()`

// Where to click: the focused element's centre (OK), or the page's main video (autoplay), in
// window coordinates (CSS px × zoom). Text fields keep their Enter.
const FOCUS_JS = `(() => {
  const el = document.activeElement
  if (!el || el === document.body) return null
  if (el.matches('input,textarea,select,[contenteditable]')) return 'type'
  const r = el.getBoundingClientRect()
  return r.width ? [r.left + r.width / 2, r.top + r.height / 2] : null
})()`
const VIDEO_JS = `(() => {
  const v = [...document.querySelectorAll('video')].filter((v) => v.offsetWidth >= innerWidth * 0.5)
    .sort((a, b) => b.offsetWidth * b.offsetHeight - a.offsetWidth * a.offsetHeight)[0]
  if (!v) return null
  if (!v.paused) return 'playing'
  const r = v.getBoundingClientRect()
  return r.bottom > 0 && r.top < innerHeight ? [r.left + r.width / 2, Math.max(r.top, 0) / 2 + Math.min(r.bottom, innerHeight) / 2] : null
})()`

app.whenReady().then(async () => {
  const ses = session.defaultSession
  await startBlocker(ses)                                       // before the first page
  ses.setPermissionRequestHandler((wc, perm, cb) => cb(perm === 'fullscreen'))   // no notification/location asks
  ses.setPermissionCheckHandler((wc, perm) => perm === 'fullscreen')

  const win = new BrowserWindow({ fullscreen: true, backgroundColor: '#000', autoHideMenuBar: true,
                                  webPreferences: { sandbox: true, contextIsolation: true, zoomFactor: zoom } })
  const wc = win.webContents
  wc.setWindowOpenHandler(() => ({ action: 'deny' }))           // pop-ups and pop-unders
  const stay = (e, url) => { if (!within(hostOf(e.url || url), allow)) e.preventDefault() }   // ads that take the page
  wc.on('will-navigate', stay)
  wc.on('will-redirect', (e) => { if (e.isMainFrame) stay(e) })
  wc.on('dom-ready', () => {
    // where the focus is, visible from the sofa
    wc.insertCSS(':focus{outline:4px solid #ffe8a3 !important;outline-offset:2px !important}')
    wc.executeJavaScript(PAGE_JS).catch(() => {})
    injectSite(wc)
  })
  const remember = (e, url, ...rest) => {
    const mainFrame = typeof rest[1] === 'boolean' ? rest[1] : true   // did-navigate-in-page: (e, url, isMainFrame)
    if (mainFrame && within(hostOf(url), allow)) fs.writeFile(lastFile, url, () => {})
  }
  wc.on('did-navigate', remember)
  wc.on('did-navigate-in-page', (e, url, isMainFrame) => { if (isMainFrame) remember(e, url) })

  // OK → a real click (trusted, like a finger): a mobile site's buttons and players answer clicks
  // and taps, not Enter, and ignore a page script's .click() (2026-10-27: its play buttons did nothing)
  const click = ([x, y]) => {
    x = Math.round(x * zoom); y = Math.round(y * zoom)
    wc.sendInputEvent({ type: 'mouseDown', x, y, button: 'left', clickCount: 1 })
    wc.sendInputEvent({ type: 'mouseUp', x, y, button: 'left', clickCount: 1 })
  }
  let typing = 0                                             // our own Enter, passed through
  wc.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown' || input.key !== 'Enter' || Date.now() - typing < 300) return
    e.preventDefault()
    wc.executeJavaScript(FOCUS_JS).then((at) => {
      if (Array.isArray(at)) return click(at)
      if (at === 'type') {                                       // a search box: its own Enter
        typing = Date.now()
        wc.sendInputEvent({ type: 'keyDown', keyCode: 'Return' })
        wc.sendInputEvent({ type: 'char', keyCode: '\r' })
        wc.sendInputEvent({ type: 'keyUp', keyCode: 'Return' })
      }
    }).catch(() => {})
  })

  // Autoplay: a page other than the start page whose main video (half the screen wide or more)
  // sits paused gets its player clicked once, as a person would (asked 2026-10-27)
  let autoFor = null
  const autoplay = (url) => {
    if (url.replace(/\/$/, '') === start.replace(/\/$/, '') || autoFor === url) return
    autoFor = url
    let tries = 0
    const look = () => wc.executeJavaScript(VIDEO_JS).then((at) => {
      if (autoFor !== url || at === 'playing') return
      if (Array.isArray(at)) click(at)                         // and look again: a player still
      if (++tries < 8) setTimeout(look, 2000)                     // loading ignores the first click
    }).catch(() => {})
    setTimeout(look, 1500)
  }
  wc.on('console-message', (e, level, message) => {
    if ((e.message ?? message) === '__tv:fullscreen') wc.executeJavaScript(FULLSCREEN_JS, true).catch(() => {})
  })
  wc.on('did-finish-load', () => autoplay(wc.getURL()))
  wc.on('did-navigate-in-page', (e, url, isMainFrame) => { if (isMainFrame) autoplay(url) })
  win.loadURL(lastUrl())
})
app.on('window-all-closed', () => app.quit())
