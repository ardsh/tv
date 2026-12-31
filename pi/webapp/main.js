// WebApp, the TV's web app (2026-10-27): the web full screen in cage, the remote driving it through
// tvd (uinput keys + DevTools). Runs on VacuumTube's Electron: ~/apps/webapp is a hard-linked
// copy of it whose resources/app is this folder (deploy.sh).
//   --name=ID       its profile (~/.config/webapp-<ID>: cookies, bookmarks, recent sites)
//   --start-url=URL where it opens; default its own home page (webapp://home/: search, bookmarks,
//                   recent sites — home/), where Back on the remote goes back to Pi TV
// Every site gets its *mobile* version (asked 2026-10-27: "the desktop version is terrible on a
// TV"; lighter too) at 1.5× zoom. Per site, sites/<domain>.json may say otherwise:
//   {"ua": "desktop"|"mobile"|"<string>", "zoom": 1.25}
// and sites/<domain>.css/.js fix the site up for the remote (see sites/_tv.js).
const { app, BrowserWindow, session, net, protocol, screen } = require('electron')
const fs = require('fs')
const path = require('path')

const arg = (n) => (process.argv.find((a) => a.startsWith(`--${n}=`)) || '').slice(n.length + 3)
const HOME = 'webapp://home/'
const start = arg('start-url') || HOME
const within = (host, domains) => domains.some((d) => host === d || host.endsWith('.' + d))
const hostOf = (url) => { try { return new URL(url).hostname } catch { return '' } }

app.setPath('userData', path.join(app.getPath('appData'), `webapp-${arg('name') || 'web'}`))
const chrome = (process.versions.chrome || '152.0.0.0').split('.')[0] + '.0.0.0'
const UAS = {
  desktop: `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${chrome} Safari/537.36`,
  mobile: `Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${chrome} Mobile Safari/537.36`,
}
app.userAgentFallback = UAS.mobile
app.commandLine.appendSwitch('enable-spatial-navigation')      // arrows move between links (sites without a script)
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required')
app.commandLine.appendSwitch('disable-features', 'WaylandWpColorManagerV1')   // washed-out colours (VacuumTube)
protocol.registerSchemesAsPrivileged([{ scheme: 'webapp', privileges: { standard: true, secure: true, supportFetchAPI: true } }])

// Per-site files in sites/: <domain>.json (settings), .css, .js — for a page on that domain or a
// subdomain of it. Read on every page load, so a deploy and a reload apply a change.
const SITES = path.join(__dirname, 'sites')
const siteFiles = (host, ext) => {
  try {
    return fs.readdirSync(SITES).filter((f) => f.endsWith(ext) && !f.startsWith('_'))
      .filter((f) => within(host, [f.slice(0, -ext.length)])).map((f) => fs.readFileSync(path.join(SITES, f), 'utf8'))
  } catch { return [] }
}
const siteConf = (host) => {
  const conf = { ua: 'mobile', zoom: 1.5 }
  for (const text of siteFiles(host, '.json')) {
    try { Object.assign(conf, JSON.parse(text)) } catch {}
  }
  return conf
}
const uaFor = (url) => { const ua = siteConf(hostOf(url)).ua; return UAS[ua] || ua }
const injectSite = (wc) => {
  const host = hostOf(wc.getURL())
  siteFiles(host, '.css').forEach((css) => wc.insertCSS(css).catch(() => {}))
  const js = siteFiles(host, '.js')
  if (!js.length) return
  const helpers = fs.readFileSync(path.join(SITES, '_tv.js'), 'utf8')
  js.forEach((code) => wc.executeJavaScript(`${helpers}\n;(() => {\n${code}\n})()`).catch((e) => console.error('site script:', e.message)))
}

// Ad blocking like uBlock Origin (asked 2026-10-27: "efficient and effective"): Ghostery's engine
// with EasyList, EasyPrivacy and uBlock's own filters — network blocking, ad elements hidden,
// scriptlets, and an ad *video* answered with blank media (a pre-roll that just failed left the
// player "loading" for ever). Prebuilt and cached, refreshed weekly.
const { ElectronBlocker } = require('@ghostery/adblocker-electron')
const engineFile = path.join(app.getPath('appData'), 'webapp-adblock.bin')   // shared by all profiles
const startBlocker = async (ses) => {
  try {
    if (Date.now() - fs.statSync(engineFile).mtimeMs > 7 * 864e5) fs.unlinkSync(engineFile)
  } catch {}
  try {
    const blocker = await ElectronBlocker.fromPrebuiltAdsAndTracking(net.fetch, {
      path: engineFile, read: fs.promises.readFile, write: fs.promises.writeFile })
    blocker.enableBlockingInSession(ses)
  } catch (e) {                                                 // offline, no cache yet: no blocking
    console.error('adblock unavailable:', e.message)
  }
}

// The home page's data: bookmarks (Google to start with) and the recent sites (one entry per
// site: its last page), in the profile.
const dataFile = (n) => path.join(app.getPath('userData'), n)
const readList = (n, dflt) => { try { return JSON.parse(fs.readFileSync(dataFile(n), 'utf8')) } catch { return dflt } }
const writeList = (n, list) => fs.writeFileSync(dataFile(n), JSON.stringify(list, null, 1))
const bookmarks = () => readList('bookmarks.json', [{ url: 'https://www.google.com/', title: 'Google' }])
const recent = () => readList('recent.json', [])
const visited = (url, title) => {
  const host = hostOf(url)
  if (!/^https?:/.test(url) || !host) return
  const list = recent().filter((r) => hostOf(r.url) !== host)
  list.unshift({ url, title: title || host, at: Date.now() })
  writeList('recent.json', list.slice(0, 12))
}
const HOME_DIR = path.join(__dirname, 'home')
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css' }
const serveHome = async (req) => {
  const u = new URL(req.url)
  const json = (o) => new Response(JSON.stringify(o), { headers: { 'content-type': 'application/json' } })
  if (u.pathname === '/data') return json({ bookmarks: bookmarks(), recent: recent() })
  if (u.pathname === '/bookmark') {                                // ?url=&title=&on=1|0
    const url = u.searchParams.get('url')
    let list = bookmarks().filter((b) => b.url !== url)
    if (u.searchParams.get('on') === '1') list.push({ url, title: u.searchParams.get('title') || hostOf(url) })
    writeList('bookmarks.json', list)
    return json({ bookmarks: list })
  }
  const name = u.pathname === '/' ? 'index.html' : path.basename(u.pathname)
  const file = name === '_tv.js' ? path.join(SITES, '_tv.js') : path.join(HOME_DIR, name)
  try {
    return new Response(fs.readFileSync(file), { headers: { 'content-type': TYPES[path.extname(file)] || 'text/plain' } })
  } catch { return new Response('not found', { status: 404 }) }
}

// In every page: a full-screen video that ends leaves full screen, and the main video (half the
// screen wide or more) asks for full screen the first time it plays — however it was started
// (asked 2026-10-27). Only the app may grant it (a page needs a fresh click), hence the message;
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
// CSS px (× the page's zoom for the window). A text field gets the keyboard (keyboard.js), and
// while that's open OK presses its key.
const KEYBOARD_JS = fs.readFileSync(path.join(__dirname, 'keyboard.js'), 'utf8')
const TEXT_FIELD = 'input:not([type=checkbox]):not([type=radio]):not([type=range]):not([type=submit]):not([type=button]),textarea,[contenteditable]'
const FOCUS_JS = `(() => {
  if (window.__tvKeyboard && window.__tvKeyboard.isOpen()) return 'kb'
  const el = document.activeElement
  if (!el || el === document.body) return null
  if (el.matches('${TEXT_FIELD}')) return 'type'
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
  protocol.handle('webapp', serveHome)
  await startBlocker(ses)                                       // before the first page
  ses.setPermissionRequestHandler((wc, perm, cb) => cb(perm === 'fullscreen'))   // no notification/location asks
  ses.setPermissionCheckHandler((wc, perm) => perm === 'fullscreen')

  const win = new BrowserWindow({ fullscreen: true, backgroundColor: '#000', autoHideMenuBar: true,
                                  webPreferences: { sandbox: true, contextIsolation: true } })
  const wc = win.webContents
  // No windows: pop-ups and pop-unders denied; a link of the same site meant to open in a new
  // tab opens here instead (one screen, one page)
  wc.setWindowOpenHandler(({ url, disposition }) => {
    const here = hostOf(wc.getURL()).replace(/^(www|m)\./, '')
    if (disposition === 'foreground-tab' && here && within(hostOf(url), [here])) setImmediate(() => wc.loadURL(url))
    return { action: 'deny' }
  })

  // Each page as its site wants it: the user agent of the page (sent with all its requests, and
  // what its scripts see) and its zoom.
  let pageUA = UAS.mobile
  ses.webRequest.onBeforeSendHeaders((d, cb) => {
    if (d.resourceType === 'mainFrame') {
      pageUA = uaFor(d.url)
      if (wc.getUserAgent() !== pageUA) wc.setUserAgent(pageUA)
    }
    cb({ requestHeaders: { ...d.requestHeaders, 'User-Agent': pageUA } })
  })
  wc.on('dom-ready', () => {
    // zooms are for a 1920-wide screen: the same layout on any TV
    wc.setZoomFactor((wc.getURL().startsWith(HOME) ? 1 : siteConf(hostOf(wc.getURL())).zoom) * screen.getPrimaryDisplay().size.width / 1920)
    // where the focus is, visible from the sofa (sites with a script draw their own)
    wc.insertCSS(':focus{outline:4px solid #ffe8a3 !important;outline-offset:2px !important}')
    wc.executeJavaScript(PAGE_JS).catch(() => {})
    wc.executeJavaScript(KEYBOARD_JS).catch(() => {})
    injectSite(wc)
  })
  wc.on('did-navigate', (e, url) => visited(url, wc.getTitle()))
  wc.on('page-title-updated', (e, title) => visited(wc.getURL(), title))

  // OK → a real click (trusted, like a finger): a mobile site's buttons and players answer clicks
  // and taps, not Enter, and ignore a page script's .click() (2026-10-27: its play buttons did nothing)
  let typing = 0                                                // our own Enter, passed through
  const click = ([x, y]) => {
    const z = wc.getZoomFactor()
    x = Math.round(x * z); y = Math.round(y * z)
    wc.sendInputEvent({ type: 'mouseDown', x, y, button: 'left', clickCount: 1 })
    wc.sendInputEvent({ type: 'mouseUp', x, y, button: 'left', clickCount: 1 })
    // a click that left a text field focused (a site's search button): the keyboard, at once
    setTimeout(() => wc.executeJavaScript(`(() => { const el = document.activeElement
      return !!(el && el.matches('${TEXT_FIELD}') && window.__tvKeyboard && window.__tvKeyboard.open()) })()`).catch(() => {}), 400)
  }
  const enter = () => {                                         // a real Enter, past our own OK handling
    typing = Date.now()
    wc.sendInputEvent({ type: 'keyDown', keyCode: 'Return' })
    wc.sendInputEvent({ type: 'char', keyCode: '\r' })
    wc.sendInputEvent({ type: 'keyUp', keyCode: 'Return' })
  }
  wc.on('before-input-event', (e, input) => {
    if (input.type !== 'keyDown' || input.key !== 'Enter' || Date.now() - typing < 300) return
    e.preventDefault()
    wc.executeJavaScript(FOCUS_JS).then((at) => {
      if (Array.isArray(at)) return click(at)
      if (at === 'type') wc.executeJavaScript('window.__tvKeyboard && window.__tvKeyboard.open()').catch(() => {})
      if (at === 'kb') wc.executeJavaScript('window.__tvKeyboard.pressCurrent()').catch(() => {})
    }).catch(() => {})
  })

  // Autoplay: a site's page (not its front page, not home) whose main video (half the screen
  // wide or more) sits paused gets its player clicked, as a person would (asked 2026-10-27)
  let autoFor = null
  const autoplay = (url) => {
    let u
    try { u = new URL(url) } catch { return }
    if (!/^https?:$/.test(u.protocol) || u.pathname === '/' || autoFor === url) return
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
    const m = e.message ?? message
    if (m === '__tv:fullscreen') wc.executeJavaScript(FULLSCREEN_JS, true).catch(() => {})
    if (m === '__tv:enter') enter()                             // the keyboard's Done
  })
  wc.on('did-finish-load', () => autoplay(wc.getURL()))
  wc.on('did-navigate-in-page', (e, url, isMainFrame) => { if (isMainFrame) autoplay(url) })
  win.loadURL(start)
})
app.on('window-all-closed', () => app.quit())
