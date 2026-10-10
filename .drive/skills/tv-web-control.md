# The TV web remote (browser.tv.*)

The "Web on the TV" section of the catalog app is a remote for a real browser on
the laptop. The phone never sends keystrokes — it calls **controls**, and a
control is a small script that talks to the site's own player.

## The pieces

| Where | What it does |
|---|---|
| `.drive/plugins/tv.plugin.ts` | the site scripts + the control manifest |
| `scripts/play-agent.py` (`drive_*`, `web_*`) | talks to the drive daemon over its unix socket, and places the window on the TV |
| `catalog/server.js` → `/api/web` | proxies phone → agent |
| `catalog/index.html` → `renderWeb()` | renders whatever controls the site declares |

The manifest is the contract. `browser.tv.sites()` returns, per site, a list of
`{ id, label, icon, kind, group }`, and the phone builds buttons/sliders/selects
from it. **Adding a site adds buttons to the phone with no UI change.**

## Adding a site

Add one entry to `SITES` in `tv.plugin.ts`:

```ts
const SOMESITE: Site = {
  id: 'somesite', label: 'Some site', icon: '📺',
  home: 'https://some.site',
  match: /(^|\.)some\.site/i,                       // tested against the hostname
  search: (q) => `https://some.site/search?q=${encodeURIComponent(q)}`,
  drop: ['seek'],                                   // generic controls that do not apply
  controls: [{ id: 'skipIntro', label: 'Skip the intro', icon: '⏭', kind: 'button', group: 'extra', whenState: 'skipIntro' }],
  ops: { skipIntro: (b) => b.evaluate(() => { /* … */ }) },
};
```

Every site inherits the generic HTML5-video ops (`playpause`, `seek`, `volume`,
`mute`, `fullscreen`, `rate`, …), so a new site works before you write anything;
only override what the generic path gets wrong. A control with `whenState: 'ad'`
appears only while `state.ad` is true; `unlessState: 'live'` hides it when
`state.live` is (that is how the scrub bar disappears on a live stream).

## Three traps, all of them paid for

1. **No named functions inside `browser.evaluate`.** The plugin is compiled with
   esbuild's `keepNames`, which rewrites `const f = () => {}` to
   `__name(() => {}, "f")`. `__name` exists in the plugin's module scope, not in
   the page, so the call dies with `__name2 is not defined`. Inline every helper.
2. **No relative imports.** drive loads a plugin by copying the single file to a
   temp dir, so `import './sites/youtube.ts'` cannot resolve. One file, by
   necessity.
3. **Chrome will not `play()` without a user gesture.** A page we navigated to
   has never seen one, so the first "Play" is a no-op. `playWithGesture()` clicks
   the video over CDP (a real gesture) and then reports settled state. Sticky
   activation lasts the document's lifetime, so it costs one click per page.

## Driving it by hand

```bash
scripts/drive.sh codemode 'return await browser.tv.open({ site: "youtube", search: "sintel" })'
scripts/drive.sh codemode 'return (await browser.tv.results()).results.slice(0,5)'
scripts/drive.sh codemode 'return await browser.tv.run({ action: "playpause" })'
scripts/drive.sh codemode 'return await browser.tv.state()'
```

The daemon holds a warm Chrome (a call is ~10 ms). If it ever answers
"harness failed before your code ran", it recycled itself into a bad relaunch —
`scripts/drive.sh stop` fixes it, and play-agent does exactly that on its own.
