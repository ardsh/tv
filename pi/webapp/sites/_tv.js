// Helpers for the site scripts (sites/<domain>.js), injected before each of them in every page.
// A site script makes its site work from the sofa: fluff hidden, videos in a grid, one remote
// stop per video. Re-read on every page load: a deploy + reload applies a change.
window.tv = window.tv || (() => {
  const tv = {}
  // CSS added by script (the site's .css file is the place for static rules)
  tv.css = (text) => {
    const s = document.createElement('style')
    s.textContent = text
    document.documentElement.appendChild(s)
  }
  tv.hide = (...selectors) => tv.css(selectors.join(',') + '{display:none !important}')
  // fn(el) once for every element matching selector, now and as the page adds more
  tv.each = (selector, fn) => {
    const run = () => document.querySelectorAll(selector).forEach((el) => {
      if (el.__tvSeen) return
      el.__tvSeen = 1
      fn(el)
    })
    run()
    new MutationObserver(run).observe(document.documentElement, { childList: true, subtree: true })
  }
  // fn() on pages whose path+query matches re, now and when a single-page site changes page
  tv.onPage = (re, fn) => {
    let last = null
    const check = () => {
      if (location.href === last) return
      last = location.href
      if (re.test(location.pathname + location.search)) fn()
    }
    check()
    setInterval(check, 1000)
  }
  // the remote starts on the first match (once the page has it), unless something has focus already
  tv.focusFirst = (selector, tries = 20) => {
    const el = document.querySelector(selector)
    if (el && (!document.activeElement || document.activeElement === document.body)) {
      el.focus({ preventScroll: true })
      el.scrollIntoView({ block: 'center' })
    } else if (!el && tries > 0) setTimeout(() => tv.focusFirst(selector, tries - 1), 500)
  }
  // The remote's arrows move only between these (asked 2026-10-27: Chromium's spatial navigation
  // wandered into hidden links and menus, and the videos weren't reachable): the nearest visible
  // match in the arrow's direction gets focus, a yellow ring, and the middle of the screen.
  // OK then clicks it (the shell). Anything else on the page is never a stop.
  tv.nav = (selector) => {
    tv.css(`.tv-focus { outline: 6px solid #ffc400 !important; outline-offset: 3px !important;
      box-shadow: 0 0 0 10px rgba(255,196,0,.25) !important; border-radius: 6px; }`)
    const stops = () => [...document.querySelectorAll(selector)].filter((el) => {
      const r = el.getBoundingClientRect()
      return r.width > 4 && r.height > 4 && getComputedStyle(el).visibility !== 'hidden'
    })
    let cur = null
    const go = (el) => {
      if (cur) cur.classList.remove('tv-focus')
      cur = el
      if (el.tabIndex < 0 && !el.hasAttribute('tabindex')) el.tabIndex = 0
      if (!el.matches('a[href],button,input,select,textarea,[tabindex]')) el.tabIndex = 0
      el.classList.add('tv-focus')
      el.focus({ preventScroll: true })
      el.scrollIntoView({ block: 'center', behavior: 'instant' })
    }
    const DIRS = { ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] }
    document.addEventListener('keydown', (e) => {
      const d = DIRS[e.key]
      if (!d || document.fullscreenElement || e.target.matches?.('input,textarea,select')) return
      e.preventDefault()
      e.stopImmediatePropagation()
      const all = stops()
      if (!cur || !cur.isConnected || !all.includes(cur)) {
        // nothing chosen yet: the first stop on screen
        const seen = all.find((el) => { const r = el.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight })
        if (seen || all[0]) go(seen || all[0])
        return
      }
      const a = cur.getBoundingClientRect()
      const ax = a.left + a.width / 2, ay = a.top + a.height / 2
      let best = null, bestScore = Infinity
      for (const el of all) {
        if (el === cur) continue
        const b = el.getBoundingClientRect()
        const bx = b.left + b.width / 2, by = b.top + b.height / 2
        // ahead in that direction (past our own edge, a little slack), scored by distance along
        // it plus twice the sideways offset: the row/column we're in wins
        const along = d[0] ? (bx - ax) * d[0] : (by - ay) * d[1]
        const edge = d[0] ? (d[0] > 0 ? b.left >= a.right - 8 : b.right <= a.left + 8)
                           : (d[1] > 0 ? b.top >= a.bottom - 8 : b.bottom <= a.top + 8)
        if (along <= 0 || !edge) continue
        const side = d[0] ? Math.abs(by - ay) : Math.abs(bx - ax)
        const score = along + side * 2
        if (score < bestScore) { bestScore = score; best = el }
      }
      if (best) go(best)
      else if (d[1] < 0) window.scrollTo({ top: 0 })            // nothing above: the top of the page
    }, true)
    tv.focusFirst = (sel) => {                                  // site scripts' start point, as a stop
      const tryIt = (n) => {
        const el = document.querySelector(sel)
        if (el) go(el)
        else if (n > 0) setTimeout(() => tryIt(n - 1), 500)
      }
      tryIt(20)
    }
  }
  return tv
})()
