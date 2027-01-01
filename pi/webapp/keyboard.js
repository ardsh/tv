// WebApp's on-screen keyboard (2026-10-27, asked: typing on any site), injected into every page.
// OK on a text field (or a click that leaves one focused, like a site's search button) opens it;
// each key goes straight into the field (native setter + input event, so the site's own suggestions
// follow), Done presses a real Enter (main.js, on "__tv:enter"), Back closes it (window.__tvBack).
// It owns the arrows while open: a window capture listener, before the page's and tv.nav's.
(() => {
  if (window.__tvKeyboard) return
  const ROWS = ['1234567890', 'qwertyuiop', 'asdfghjkl@', 'zxcvbnm.-_', ['space', '⌫', 'Clear', 'Done']]
  let host = null, root = null, field = null, keys = [], at = [1, 0]

  const setValue = (v) => {
    const proto = field instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
    const set = Object.getOwnPropertyDescriptor(proto, 'value').set
    if (field.isContentEditable) field.textContent = v
    else set.call(field, v)
    field.dispatchEvent(new Event('input', { bubbles: true }))
    root.getElementById('text').textContent = v
  }
  const value = () => (field.isContentEditable ? field.textContent : field.value) || ''

  const build = () => {
    host = document.createElement('div')
    host.style.cssText = 'position:fixed;inset:0;z-index:2147483646'
    root = host.attachShadow({ mode: 'open' })
    root.innerHTML = `<style>
      .back { position: fixed; left: 0; right: 0; bottom: 0; background: rgba(12,13,16,.96); padding: 26px 0 34px;
              display: flex; flex-direction: column; align-items: center; font: 500 26px system-ui, sans-serif; color: #eee; }
      #text { width: 1180px; min-height: 58px; background: #1e2025; border-radius: 14px; padding: 12px 24px; box-sizing: border-box;
              font-size: 32px; margin-bottom: 18px; white-space: pre; overflow: hidden; }
      #text:empty::before { content: 'Type…'; color: #666; }
      .row { display: flex; gap: 10px; margin: 5px 0; }
      button { width: 108px; height: 70px; font: inherit; font-size: 28px; background: #2a2d34; color: #eee; border: 0; border-radius: 12px; }
      button.wide { width: 228px; } button.done { background: #2f6f3e; }
      button.on { outline: 4px solid #ffe8a3; outline-offset: 2px; box-shadow: 0 0 18px 2px rgba(255,232,163,.45); }
      .hint { color: #888; font-size: 18px; margin-top: 12px; }
    </style><div class="back"><div id="text"></div><div id="keys"></div>
      <div class="hint">◀◀ delete · ▶▶ space · ■ clear · ▶ done · digits type · or type on Pi TV's phone page · Back closes</div></div>`
    const box = root.getElementById('keys')
    keys = ROWS.map((r) => {
      const row = document.createElement('div')
      row.className = 'row'
      box.appendChild(row)
      return [...r].length && Array.isArray(r) ? r.map((k) => key(row, k, true)) : [...r].map((k) => key(row, k))
    })
    host.addEventListener('click', (e) => {
      const b = e.composedPath().find((n) => n.tagName === 'BUTTON')
      if (b) press(b.dataset.k)
    })
  }
  const key = (row, k, wide) => {
    const b = document.createElement('button')
    b.dataset.k = k
    b.textContent = k
    if (wide) b.className = k === 'Done' ? 'wide done' : 'wide'
    b.tabIndex = -1
    row.appendChild(b)
    return b
  }
  const mark = () => {
    keys.flat().forEach((b) => b.classList.remove('on'))
    const b = keys[at[0]][at[1]]
    b.classList.add('on')
    b.focus({ preventScroll: true })
  }
  const press = (k) => {
    const v = value()
    if (k === 'Done') { close(); field.focus(); console.log('__tv:enter'); return }
    setValue(k === '⌫' ? v.slice(0, -1) : k === 'Clear' ? '' : k === 'space' ? v + ' ' : v + k)
  }
  const onKey = (e) => {
    if (!host || !host.isConnected) return
    const moves = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] }
    if (moves[e.key]) {
      const [dr, dc] = moves[e.key]
      const r = Math.max(0, Math.min(keys.length - 1, at[0] + dr))
      // rows of different lengths: keep the same place across the row, as a fraction
      const c = dr ? Math.round((at[1] / Math.max(1, keys[at[0]].length - 1)) * (keys[r].length - 1)) : at[1] + dc
      at = [r, Math.max(0, Math.min(keys[r].length - 1, c))]
      mark()
    } else if (/^[0-9]$/.test(e.key)) press(e.key)
    else if (e.key === 'Backspace') press('⌫')
    else return
    e.preventDefault()
    e.stopImmediatePropagation()
  }
  const close = () => {
    host.remove()
    window.removeEventListener('keydown', onKey, true)
    window.__tvBack = prevBack
  }
  let prevBack
  const open = () => {
    const el = document.activeElement?.shadowRoot?.activeElement || document.activeElement
    if (!el || !el.matches('input:not([type=checkbox]):not([type=radio]):not([type=range]),textarea,[contenteditable]')) return false
    if (host && host.isConnected) return true
    field = el
    if (!host) build()
    document.documentElement.appendChild(host)
    root.getElementById('text').textContent = value()
    at = [1, 0]
    mark()
    window.addEventListener('keydown', onKey, true)
    prevBack = window.__tvBack
    window.__tvBack = () => { close(); field.focus(); return true }
    return true
  }
  // A phone may type too (tvd asks, /type): what the field is for and holds, or null with the keyboard closed
  window.__tvText = {
    get: () => !window.__tvKeyboard.isOpen() ? null : { title: field.placeholder || field.getAttribute('aria-label') || location.hostname,
                                                        text: field.type === 'password' ? '' : value(), private: field.type === 'password' },
    set: (v, done) => { if (!window.__tvKeyboard.isOpen()) return false; setValue(v); if (done) press('Done'); return true },
  }
  window.__tvKeyboard = { open, isOpen: () => !!(host && host.isConnected), pressCurrent: () => press(keys[at[0]][at[1]].dataset.k) }
  // The remote's media keys while it's open (tvd asks first, 2026-10-29): ⏪ delete, ⏩ space,
  // ■ clear, ▶/⏸ Done — as on the TV menu's keyboard
  const MEDIA = { rewind: '⌫', fastforward: 'space', stop: 'Clear', play: 'Done', pause: 'Done' }
  window.__tvKbKey = (name) => {
    if (!window.__tvKeyboard.isOpen() || !MEDIA[name]) return false
    press(MEDIA[name])
    return true
  }
})()
