// browser.tv.* — the TV app's web remote.  The phone shows CONTROLS; this file
// decides what those controls ARE and what they DO on each site.
//
// The shape of the deal:
//   sites()  → a MANIFEST (pure data: id, label, controls[]).  The phone renders
//              buttons straight from it, so adding a site here adds buttons there
//              with no UI change.
//   state()  → what is on screen right now, on whichever site is loaded.
//   run()    → perform one control by id.
//   open()   → navigate (a url, a site's home, or a site search).
//
// A site is a small object: match patterns, controls, and an `ops` table.  Every
// site inherits the GENERIC HTML5-video ops, so a brand-new site already has
// play/pause/seek/volume before anyone writes a line for it; a site entry only
// has to cover what the generic path gets wrong (YouTube's player API, Netflix's
// session API, "skip ad", "next episode").
//
// LOADER NOTE: drive imports a plugin by copying the single file to a temp dir,
// so a relative `import './sites/youtube.ts'` would NOT resolve.  Everything for
// every site therefore lives in this one file, by necessity.  See
// .drive/skills/tv-web-control.md.
import { createNamespace, createCommand, type Browser } from 'drive-codemode/plugin-api';

// ── control vocabulary the phone knows how to render ────────────────────────────
// kind: button = tap once · range = slider (min/max/step, current value from state)
//       select = dropdown (options come from state.options[id]) · text = a field + submit
type Control = {
  id: string;
  label: string;            // accessible name; also the tooltip
  icon?: string;            // what the button shows when there is room for one glyph
  kind: 'button' | 'range' | 'select' | 'text';
  group: 'transport' | 'seek' | 'sound' | 'screen' | 'extra' | 'find';
  min?: number; max?: number; step?: number;
  placeholder?: string;
  hint?: string;
  // Render it only when state says it applies right now (e.g. "Skip ad"), or
  // hide it when state says it does not (a live stream has no position to drag).
  whenState?: string;
  unlessState?: string;
};

type Ops = Record<string, (browser: Browser, value: unknown) => Promise<unknown>>;

type Site = {
  id: string;
  label: string;
  icon?: string;
  home?: string;
  match: RegExp;
  search?: (query: string) => string;
  controls: Control[];      // appended to the generic ones
  drop?: string[];          // generic controls that do not apply here
  ops: Ops;
};

// ── the generic HTML5 engine ────────────────────────────────────────────────────
// ONE page function handles every generic op.  It must be self-contained: drive
// stringifies it into the page, so it cannot close over anything in this file.
//
// AND it must not name any inner function.  The plugin is compiled by esbuild
// with keepNames, which rewrites `const f = () => {}` into `__name(() => {}, "f")`
// — a helper that exists in the plugin's module scope and NOT in the page, so a
// named helper inside evaluate() dies with "__name2 is not defined".  Every
// helper here is therefore inlined, and the state object is built once at the end
// instead of by a read() function.
function pageOp(browser: Browser, op: string, value: unknown = null) {
  return browser.evaluate((op: string, value: any) => {
    // The video that matters is the biggest one that has actually loaded — sites
    // litter the DOM with hidden preview/ad <video> elements.
    const media = (Array.from(document.querySelectorAll('video')) as HTMLVideoElement[])
      .filter((v) => v.readyState > 0 || v.currentSrc || v.src)
      .sort((a, b) => b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0] || null;
    let error: string | null = null;
    if (!media && ['playpause', 'play', 'pause', 'seek', 'nudge', 'volume', 'mute', 'rate'].includes(op)) {
      error = 'No video on this page';
    } else switch (op) {
      case 'state': break;
      case 'playpause': media!.paused ? media!.play() : media!.pause(); break;
      case 'play': media!.play(); break;
      case 'pause': media!.pause(); break;
      case 'seek': media!.currentTime = Math.max(0, Number(value) || 0); break;
      case 'nudge': media!.currentTime = Math.max(0, media!.currentTime + (Number(value) || 0)); break;
      case 'volume': media!.volume = Math.min(1, Math.max(0, (Number(value) || 0) / 100)); media!.muted = false; break;
      case 'mute': media!.muted = !media!.muted; break;
      case 'rate': media!.playbackRate = Number(value) || 1; break;
      case 'fullscreen':
        if (document.fullscreenElement) document.exitFullscreen();
        else (media || document.documentElement).requestFullscreen?.();
        break;
      case 'scroll': window.scrollBy({ top: (Number(value) || 0) * window.innerHeight * 0.8, behavior: 'smooth' }); break;
      default: error = `Unknown control: ${op}`;
    }
    return {
      ok: !error, error,
      hasVideo: !!media,
      playing: media ? !media.paused && !media.ended : false,
      position: media && isFinite(media.currentTime) ? media.currentTime : null,
      duration: media && isFinite(media.duration) ? media.duration : null,
      // Infinity means a genuine live/endless stream; NaN just means "not loaded yet".
      live: !!media && media.duration === Infinity,
      volume: media ? Math.round(media.volume * 100) : null,
      muted: media ? media.muted : null,
      rate: media ? media.playbackRate : null,
      fullscreen: !!document.fullscreenElement,
      title: document.title,
      url: location.href,
    };
  }, op, value);
}

// Playback controls are gated on there being something to play: an article page
// showing a dead scrub bar reads as a broken remote.
const GENERIC_CONTROLS: Control[] = [
  { id: 'back10', label: 'Back 10 seconds', icon: '⏪', kind: 'button', group: 'transport', whenState: 'hasVideo' },
  { id: 'playpause', label: 'Play or pause', icon: '⏯', kind: 'button', group: 'transport', whenState: 'hasVideo' },
  { id: 'fwd30', label: 'Forward 30 seconds', icon: '⏩', kind: 'button', group: 'transport', whenState: 'hasVideo' },
  { id: 'seek', label: 'Position', kind: 'range', group: 'seek', min: 0, max: 100, step: 1, whenState: 'hasVideo', unlessState: 'live' },
  { id: 'volume', label: 'Page volume', kind: 'range', group: 'sound', min: 0, max: 100, step: 5, whenState: 'hasVideo' },
  { id: 'mute', label: 'Mute the page', icon: '🔇', kind: 'button', group: 'sound', whenState: 'hasVideo' },
  { id: 'fullscreen', label: 'Fullscreen', icon: '⛶', kind: 'button', group: 'screen', whenState: 'hasVideo' },
  { id: 'rate', label: 'Speed', kind: 'select', group: 'extra', whenState: 'hasVideo' },
];

const RATES = ['0.5', '0.75', '1', '1.25', '1.5', '1.75', '2'];

const GENERIC_OPS: Ops = {
  back10: (b) => pageOp(b, 'nudge', -10),
  fwd30: (b) => pageOp(b, 'nudge', 30),
  playpause: (b) => pageOp(b, 'playpause'),
  play: (b) => pageOp(b, 'play'),
  pause: (b) => pageOp(b, 'pause'),
  seek: (b, v) => pageOp(b, 'seek', v),
  nudge: (b, v) => pageOp(b, 'nudge', v),
  volume: (b, v) => pageOp(b, 'volume', v),
  mute: (b) => pageOp(b, 'mute'),
  rate: (b, v) => pageOp(b, 'rate', v),
  fullscreen: (b) => pageOp(b, 'fullscreen'),
  scroll: (b, v) => pageOp(b, 'scroll', v),
  state: (b) => pageOp(b, 'state'),
};

// ── YouTube ─────────────────────────────────────────────────────────────────────
// #movie_player is a real API object, and it is the only thing that reports an ad
// correctly, survives SPA navigation, and can advance the queue.  Drive it in
// preference to the raw <video>; fall back to the generic path if it is missing
// (the /tv "leanback" build has no such element).
function ytOp(browser: Browser, op: string, value: unknown = null) {
  return browser.evaluate((op: string, value: any) => {
    const player = document.getElementById('movie_player') as any;
    const media = document.querySelector('video') as HTMLVideoElement | null;
    if (!player?.getPlayerState) return { ok: false, error: 'no-api' };
    const ad = !!document.querySelector('.ad-showing, .ytp-ad-player-overlay');
    const data = player.getVideoData?.() || {};
    let error: string | null = null;
    switch (op) {
      case 'state': break;
      case 'playpause': player.getPlayerState() === 1 ? player.pauseVideo() : player.playVideo(); break;
      case 'play': player.playVideo(); break;
      case 'pause': player.pauseVideo(); break;
      case 'seek': player.seekTo(Math.max(0, Number(value) || 0), true); break;
      case 'nudge': player.seekTo(Math.max(0, player.getCurrentTime() + (Number(value) || 0)), true); break;
      case 'volume': player.unMute(); player.setVolume(Math.min(100, Math.max(0, Number(value) || 0))); break;
      case 'mute': player.isMuted() ? player.unMute() : player.mute(); break;
      case 'rate': player.setPlaybackRate(Number(value) || 1); break;
      case 'quality': player.setPlaybackQualityRange?.(String(value), String(value)); break;
      case 'next': player.nextVideo?.(); break;
      case 'prev': player.previousVideo?.(); break;
      case 'captions': (document.querySelector('.ytp-subtitles-button') as HTMLElement | null)?.click(); break;
      case 'theater': (document.querySelector('.ytp-size-button') as HTMLElement | null)?.click(); break;
      case 'fullscreen': {
        // The player's own button keeps YouTube's chrome in sync; the raw
        // Fullscreen API leaves it thinking it is still windowed.
        const button = document.querySelector('.ytp-fullscreen-button') as HTMLElement | null;
        if (button) button.click();
        else if (document.fullscreenElement) document.exitFullscreen();
        else document.documentElement.requestFullscreen?.();
        break;
      }
      case 'skipAd': {
        const skip = document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern') as HTMLElement | null;
        if (skip) skip.click();
        else if (ad && media) media.currentTime = media.duration || 0;  // unskippable: run it out
        else error = 'No ad to skip right now';
        break;
      }
      default: error = `Unknown control: ${op}`;
    }
    return {
      ok: !error, error,
      hasVideo: !!media,
      playing: player.getPlayerState() === 1,
      buffering: player.getPlayerState() === 3,
      position: isFinite(player.getCurrentTime?.()) ? player.getCurrentTime() : null,
      duration: isFinite(player.getDuration?.()) ? player.getDuration() : null,
      // A live stream reports a duration, but it is a sliding window — the phone
      // must not draw a scrub bar for it.
      // The live badge is always in the DOM — only its visibility means anything.
      live: !!data.isLive || !!(document.querySelector('.ytp-live-badge') as HTMLElement | null)?.offsetParent,
      volume: isFinite(player.getVolume?.()) ? player.getVolume() : null,
      muted: !!player.isMuted?.(),
      rate: player.getPlaybackRate?.() ?? 1,
      fullscreen: !!document.fullscreenElement,
      video: data.title || null,
      channel: data.author || null,
      ad,
      captions: !!document.querySelector('.ytp-subtitles-button[aria-pressed="true"]'),
      options: {
        rate: (player.getAvailablePlaybackRates?.() || []).map(String),
        quality: player.getAvailableQualityLevels?.() || [],
      },
      title: document.title,
      url: location.href,
    };
  }, op, value);
}

// Read the result grid / home feed as a pickable list.  This is what turns the
// phone into a real remote: search on the phone, see titles, tap one, it plays.
function ytResults(browser: Browser) {
  return browser.evaluate(() => {
    const rows = Array.from(document.querySelectorAll(
      'ytd-video-renderer, ytd-rich-item-renderer, ytd-compact-video-renderer, ytd-playlist-renderer',
    )).slice(0, 30);
    return rows.map((row) => {
      const link = row.querySelector('a#thumbnail[href], a#video-title[href], a.yt-simple-endpoint[href]') as HTMLAnchorElement | null;
      const titleEl = row.querySelector('#video-title, yt-formatted-string#video-title, h3 a') as HTMLElement | null;
      const channelEl = row.querySelector('ytd-channel-name a, #channel-name a, #text.ytd-channel-name') as HTMLElement | null;
      const lengthEl = row.querySelector('ytd-thumbnail-overlay-time-status-renderer, .badge-shape-wiz__text, #time-status') as HTMLElement | null;
      return {
        title: String(titleEl?.textContent || link?.getAttribute('title') || '').replace(/\s+/g, ' ').trim(),
        channel: String(channelEl?.textContent || '').replace(/\s+/g, ' ').trim(),
        // The badge repeats itself (visible text + a11y label) — keep one clock.
        length: (String(lengthEl?.textContent || '').match(/\d+:\d{2}(:\d{2})?/) || [''])[0],
        meta: Array.from(row.querySelectorAll('#metadata-line span, .inline-metadata-item'))
          .map((s) => String(s.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean).join(' · '),
        url: link?.href || null,
        thumb: (row.querySelector('img') as HTMLImageElement | null)?.src || null,
      };
    }).filter((r) => r.title && r.url);
  });
}

const YOUTUBE: Site = {
  id: 'youtube',
  label: 'YouTube',
  icon: '▶',
  home: 'https://www.youtube.com',
  match: /(^|\.)youtube\.com|(^|\.)youtu\.be/i,
  search: (q) => `https://www.youtube.com/results?search_query=${encodeURIComponent(q)}`,
  controls: [
    { id: 'prev', label: 'Previous video', icon: '⏮', kind: 'button', group: 'transport', whenState: 'hasVideo' },
    { id: 'next', label: 'Next video', icon: '⏭', kind: 'button', group: 'transport', whenState: 'hasVideo' },
    { id: 'skipAd', label: 'Skip the ad', icon: '⏭ Ad', kind: 'button', group: 'extra', whenState: 'ad' },
    { id: 'captions', label: 'Subtitles', icon: 'CC', kind: 'button', group: 'screen', whenState: 'hasVideo' },
    { id: 'theater', label: 'Theater mode', icon: '▭', kind: 'button', group: 'screen', whenState: 'hasVideo' },
    { id: 'quality', label: 'Quality', kind: 'select', group: 'extra', whenState: 'hasVideo' },
    { id: 'find', label: 'Search YouTube', kind: 'text', group: 'find', placeholder: 'Search YouTube…', hint: 'Results appear below — tap one to play it on the TV.' },
  ],
  ops: {
    // Every generic verb goes through the player API first and only falls back to
    // the raw <video> when the API is absent (e.g. the /tv build).
    ...Object.fromEntries(['playpause', 'play', 'pause', 'seek', 'nudge', 'volume', 'mute', 'rate', 'fullscreen']
      .map((op) => [op, async (b: Browser, v: unknown) => {
        const viaApi = await ytOp(b, op, v) as any;
        return viaApi?.error === 'no-api' ? pageOp(b, op, v) : viaApi;
      }])),
    // A results or feed page has no player, only hover previews — reporting those
    // as "a video" would hand the phone transport buttons that control nothing.
    // What it has instead is a LIST, which is the thing worth showing.
    state: async (b: Browser) => {
      const viaApi = await ytOp(b, 'state') as any;
      if (viaApi?.error !== 'no-api') {
        // #movie_player exists on a results page too — it is the hover preview.
        const listing = /\/results|\/feed\//.test(String(viaApi.url || ''));
        return { ...viaApi, list: listing, hasVideo: listing ? false : viaApi.hasVideo };
      }
      const generic = await pageOp(b, 'state') as any;
      const listing = /youtube\.com\/?($|\?|#)|\/results|\/feed\//.test(String(generic.url || ''));
      return { ...generic, hasVideo: listing ? false : generic.hasVideo, list: listing };
    },
    back10: (b) => ytOp(b, 'nudge', -10),
    fwd30: (b) => ytOp(b, 'nudge', 30),
    next: (b) => ytOp(b, 'next'),
    prev: (b) => ytOp(b, 'prev'),
    skipAd: (b) => ytOp(b, 'skipAd'),
    captions: (b) => ytOp(b, 'captions'),
    theater: (b) => ytOp(b, 'theater'),
    quality: (b, v) => ytOp(b, 'quality', v),
    find: async (b, v) => {
      await b.goto(`https://www.youtube.com/results?search_query=${encodeURIComponent(String(v ?? ''))}`, { wait: true });
      return { ok: true, results: await ytResults(b) };
    },
    results: async (b) => ({ ok: true, results: await ytResults(b) }),
  },
};

// ── Netflix ─────────────────────────────────────────────────────────────────────
// The cadmium player is reachable from the page's own global; the raw <video> is
// DRM-wrapped and ignores currentTime writes, so seeking MUST go through it.
function nfOp(browser: Browser, op: string, value: unknown = null) {
  return browser.evaluate((op: string, value: any) => {
    const w = window as any;
    const api = w.netflix?.appContext?.state?.playerApp?.getAPI?.();
    const vp = api?.videoPlayer;
    const id = vp?.getAllPlayerSessionIds?.()?.[0];
    const player = id ? vp.getVideoPlayerBySessionId(id) : null;
    if (!player) return { ok: false, error: 'no-api' };
    let error: string | null = null;
    switch (op) {
      case 'state': break;
      case 'playpause': player.isPaused() ? player.play() : player.pause(); break;
      case 'play': player.play(); break;
      case 'pause': player.pause(); break;
      case 'seek': player.seek(Math.max(0, Number(value) || 0) * 1000); break;
      case 'nudge': player.seek(Math.max(0, player.getCurrentTime() + (Number(value) || 0) * 1000)); break;
      case 'volume': player.setVolume(Math.min(1, Math.max(0, (Number(value) || 0) / 100))); break;
      case 'mute': player.setMuted(!player.isMuted()); break;
      case 'skipIntro': {
        const el = document.querySelector('[data-uia="player-skip-intro"], [data-uia="player-skip-recap"]') as HTMLElement | null;
        if (el) el.click(); else error = 'Nothing to skip right now';
        break;
      }
      case 'nextEpisode': {
        const el = document.querySelector('[data-uia="next-episode-seamless-button"], [data-uia="control-next"]') as HTMLElement | null;
        if (el) el.click(); else error = 'No next episode is offered right now';
        break;
      }
      default: error = `Unknown control: ${op}`;
    }
    return {
      ok: !error, error,
      hasVideo: true,
      playing: !player.isPaused?.(),
      position: isFinite(player.getCurrentTime?.()) ? player.getCurrentTime() / 1000 : null,
      duration: isFinite(player.getDuration?.()) ? player.getDuration() / 1000 : null,
      volume: typeof player.getVolume === 'function' ? Math.round(player.getVolume() * 100) : null,
      muted: !!player.isMuted?.(),
      fullscreen: !!document.fullscreenElement,
      skipIntro: !!document.querySelector('[data-uia="player-skip-intro"], [data-uia="player-skip-recap"]'),
      nextEpisode: !!document.querySelector('[data-uia="next-episode-seamless-button"], [data-uia="control-next"]'),
      title: document.title,
      url: location.href,
    };
  }, op, value);
}

const NETFLIX: Site = {
  id: 'netflix',
  label: 'Netflix',
  icon: 'N',
  home: 'https://www.netflix.com',
  match: /(^|\.)netflix\.com/i,
  search: (q) => `https://www.netflix.com/search?q=${encodeURIComponent(q)}`,
  drop: ['rate'],
  controls: [
    { id: 'skipIntro', label: 'Skip the intro', icon: '⏭ Intro', kind: 'button', group: 'extra', whenState: 'skipIntro' },
    { id: 'nextEpisode', label: 'Next episode', icon: '⏭', kind: 'button', group: 'transport', whenState: 'nextEpisode' },
  ],
  ops: {
    ...Object.fromEntries(['playpause', 'play', 'pause', 'seek', 'nudge', 'volume', 'mute', 'state']
      .map((op) => [op, async (b: Browser, v: unknown) => {
        const viaApi = await nfOp(b, op, v) as any;
        return viaApi?.error === 'no-api' ? pageOp(b, op, v) : viaApi;
      }])),
    back10: (b) => nfOp(b, 'nudge', -10),
    fwd30: (b) => nfOp(b, 'nudge', 30),
    skipIntro: (b) => nfOp(b, 'skipIntro'),
    nextEpisode: (b) => nfOp(b, 'nextEpisode'),
  },
};

// ── Twitch ──────────────────────────────────────────────────────────────────────
// A live stream has no meaningful position, so the seek bar is dropped and
// "jump to live" replaces it.
const TWITCH: Site = {
  id: 'twitch',
  label: 'Twitch',
  icon: '📺',
  home: 'https://www.twitch.tv',
  match: /(^|\.)twitch\.tv/i,
  search: (q) => `https://www.twitch.tv/search?term=${encodeURIComponent(q)}`,
  drop: ['seek', 'fwd30'],
  controls: [
    { id: 'live', label: 'Jump to live', icon: '⏭ Live', kind: 'button', group: 'transport', whenState: 'hasVideo' },
    { id: 'chat', label: 'Show or hide chat', icon: '💬', kind: 'button', group: 'screen' },
  ],
  ops: {
    live: (b) => b.evaluate(() => {
      const v = document.querySelector('video') as HTMLVideoElement | null;
      if (!v) return { ok: false, error: 'No video on this page' };
      const end = v.seekable.length ? v.seekable.end(v.seekable.length - 1) : null;
      if (end != null) v.currentTime = end;
      return { ok: true, position: v.currentTime };
    }),
    chat: (b) => b.evaluate(() => {
      const el = document.querySelector('[data-a-target="right-column__toggle-collapse-btn"], [data-a-target="channel-page-collapse-chat-button"]') as HTMLElement | null;
      el?.click();
      return { ok: !!el, error: el ? undefined : 'Chat toggle not found on this page' };
    }),
  },
};

const GENERIC: Site = {
  id: 'generic',
  label: 'This page',
  icon: '🌐',
  match: /.*/,
  controls: [
    { id: 'scrollDown', label: 'Scroll down', icon: '▽', kind: 'button', group: 'screen' },
    { id: 'scrollUp', label: 'Scroll up', icon: '△', kind: 'button', group: 'screen' },
  ],
  ops: {
    scrollDown: (b) => pageOp(b, 'scroll', 1),
    scrollUp: (b) => pageOp(b, 'scroll', -1),
  },
};

const SITES: Site[] = [YOUTUBE, NETFLIX, TWITCH, GENERIC];

// Chrome refuses a SCRIPTED play() until the document has seen a real user
// gesture, and a page we navigated to has never seen one — so "Play" from the
// phone silently did nothing on a freshly-opened video.  A CDP click IS a real
// gesture, so when play() is ignored, click the player once.  Sticky activation
// lasts the document's lifetime, so this happens at most once per page.
async function playWithGesture(browser: Browser, ops: Ops) {
  const box = await browser.evaluate(() => {
    const video = document.querySelector('video') as HTMLElement | null;
    if (!video) return null;
    const rect = video.getBoundingClientRect();
    if (rect.width < 50 || rect.height < 50) return null;
    return { x: Math.round(rect.x + rect.width / 2), y: Math.round(rect.y + rect.height / 2) };
  }) as { x: number; y: number } | null;
  if (!box) return null;
  await browser.click(box.x, box.y);
  // Give the player a moment, then correct it: the click toggles, so if it landed
  // while the video was already starting it may have paused it instead.  A
  // play() works now — the gesture is in.  Report only settled state, so the
  // phone never draws "paused" over a video that is in fact running.
  let state: any = null;
  for (let attempt = 0; attempt < 5; attempt++) {
    await new Promise((done) => setTimeout(done, 400));
    state = await ops.state(browser, null).catch(() => null) as any;
    if (state?.playing) return state;
    if (attempt === 1) await ops.play(browser, null).catch(() => null);
  }
  return state;
}

// Controls a site actually offers = generic minus its drops, plus its own.
const controlsFor = (site: Site): Control[] => [
  ...GENERIC_CONTROLS.filter((c) => !site.drop?.includes(c.id)),
  ...site.controls,
];
const opsFor = (site: Site): Ops => ({ ...GENERIC_OPS, ...site.ops });
const siteFor = (url: string): Site => SITES.find((s) => s !== GENERIC && s.match.test(new URL(url, 'http://x').hostname)) ?? GENERIC;

const manifest = (site: Site) => ({
  id: site.id,
  label: site.label,
  icon: site.icon ?? null,
  home: site.home ?? null,
  searchable: !!site.search,
  controls: controlsFor(site),
});

// Speeds are fixed for everything but YouTube, which reports its own.
const withOptions = (state: any) => ({
  ...state,
  options: { rate: RATES, ...(state?.options ?? {}) },
});

export const tv = createNamespace({
  description: 'the TV web remote: a per-site control surface the phone renders and calls',

  sites: createCommand({
    description: 'every site this remote knows, with the controls each one offers',
    whenToUse: 'to build or refresh the remote UI — pure data, no page access',
    returns: '{ sites: [{ id, label, icon, home, searchable, controls: [{ id, label, icon, kind, group }] }] }',
    run: async () => ({ sites: SITES.map(manifest) }),
  }),

  state: createCommand({
    description: 'what is playing on the current page, read through that site\'s own player',
    whenToUse: 'to poll the remote — call it after every run() too',
    returns: '{ site, label, controls, playing, position, duration, volume, muted, title, url, … }',
    run: async (_opts: unknown, browser: Browser) => {
      const url = browser.url();
      const site = siteFor(url);
      const state = await opsFor(site).state(browser, null) as any;
      return { ...withOptions(state), site: site.id, label: site.label, controls: controlsFor(site), url };
    },
  }),

  run: createCommand({
    description: 'perform one control by id on the current site (falls back to the generic video engine)',
    whenToUse: 'every button/slider on the phone remote lands here',
    positional: ['action', 'value?'],
    keys: ['action', 'value'],
    returns: '{ ok, error?, …the same fields as state() }',
    run: async (opts: { action?: string; value?: unknown }, browser: Browser) => {
      const url = browser.url();
      const site = siteFor(url);
      const ops = opsFor(site);
      const action = String(opts?.action ?? '');
      const op = ops[action];
      if (!op) return { ok: false, error: `${site.label} has no control called "${action}"`, site: site.id };
      // Knowing whether the tap MEANT "start playing" needs the state before it.
      const wantsPlay = action === 'play'
        || (action === 'playpause' && !(await ops.state(browser, null).catch(() => null) as any)?.playing);
      let result = await op(browser, opts?.value ?? null) as any;
      if (wantsPlay && result?.playing === false && !result?.buffering)
        result = await playWithGesture(browser, ops) ?? result;
      // Always answer with fresh state so the phone never has to poll twice.
      const after = action === 'state' ? result : await ops.state(browser, null).catch(() => ({}));
      return { ok: result?.ok !== false, ...withOptions(after), ...(result?.results ? { results: result.results } : {}),
        error: result?.error, site: site.id, label: site.label, controls: controlsFor(site), url: browser.url() };
    },
  }),

  open: createCommand({
    description: 'open a page: a url, a known site by id, or a search on that site',
    whenToUse: 'the address bar and the site tiles on the phone',
    positional: ['url?'],
    keys: ['url', 'site', 'search'],
    returns: '{ ok, site, controls, …state }',
    run: async (opts: { url?: string; site?: string; search?: string }, browser: Browser) => {
      const named = opts?.site ? SITES.find((s) => s.id === opts.site) : null;
      const query = String(opts?.search ?? '').trim();
      let target = String(opts?.url ?? '').trim();
      if (!target && named) target = query && named.search ? named.search(query) : (named.home ?? '');
      if (!target && query) target = `https://duckduckgo.com/?q=${encodeURIComponent(query)}`;
      if (!target) return { ok: false, error: 'Nothing to open' };
      if (!/^https?:\/\//i.test(target)) target = `https://${target}`;
      await browser.goto(target, { wait: true });
      const site = siteFor(browser.url());
      const state = await opsFor(site).state(browser, null).catch(() => ({}));
      return { ok: true, ...withOptions(state), site: site.id, label: site.label, controls: controlsFor(site), url: browser.url() };
    },
  }),

  results: createCommand({
    description: 'the pickable list on a results/feed page (YouTube today)',
    whenToUse: 'after open({site:"youtube", search}) — show the list on the phone',
    returns: '{ results: [{ title, channel, length, meta, url, thumb }] }',
    run: async (_opts: unknown, browser: Browser) => {
      const site = siteFor(browser.url());
      const op = opsFor(site).results;
      if (!op) return { results: [], note: `${site.label} has no pickable list` };
      return op(browser, null);
    },
  }),
});
