// The TV's web shell (2026-10-27): one site full screen in cage, the remote driving it through
// tvd (uinput keys + DevTools). Runs on VacuumTube's Electron: ~/apps/web-shell is a hard-linked
// copy of it whose resources/app is this folder (deploy.sh). Nothing site-specific lives here:
//   --start-url=URL  --name=ID (its own profile)  --allow=a.com,b.com  --block=ads.com,...
const { app, BrowserWindow, session } = require('electron')
const path = require('path')

const arg = (n) => (process.argv.find((a) => a.startsWith(`--${n}=`)) || '').slice(n.length + 3)
const start = arg('start-url')
const list = (s) => s.split(',').map((d) => d.trim()).filter(Boolean)
const allow = list(arg('allow') || new URL(start).hostname.replace(/^www\./, ''))
const block = list(arg('block'))
const within = (host, domains) => domains.some((d) => host === d || host.endsWith('.' + d))
const hostOf = (url) => { try { return new URL(url).hostname } catch { return '' } }

app.setPath('userData', path.join(app.getPath('appData'), `tv-web-${arg('name') || 'site'}`))
app.userAgentFallback = app.userAgentFallback.replace(/ (Electron|tv-web)\/\S+/g, '')   // a plain Chrome
app.commandLine.appendSwitch('enable-spatial-navigation')      // arrows move between links, OK opens
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required')
app.commandLine.appendSwitch('disable-features', 'WaylandWpColorManagerV1')   // washed-out colours (VacuumTube)

app.whenReady().then(() => {
  session.defaultSession.webRequest.onBeforeRequest((d, cb) => cb({ cancel: within(hostOf(d.url), block) }))
  const win = new BrowserWindow({ fullscreen: true, backgroundColor: '#000', autoHideMenuBar: true,
                                  webPreferences: { sandbox: true, contextIsolation: true } })
  const wc = win.webContents
  wc.setWindowOpenHandler(() => ({ action: 'deny' }))           // pop-ups and pop-unders
  const stay = (e, url) => { if (!within(hostOf(e.url || url), allow)) e.preventDefault() }   // ads that take the page
  wc.on('will-navigate', stay)
  wc.on('will-redirect', (e) => { if (e.isMainFrame) stay(e) })
  // where the focus is, visible from the sofa
  wc.on('dom-ready', () => wc.insertCSS(':focus{outline:6px solid #ffc400 !important;outline-offset:2px !important}'))
  win.loadURL(start)
})
app.on('window-all-closed', () => app.quit())
