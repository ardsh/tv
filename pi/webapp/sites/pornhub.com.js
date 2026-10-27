// Pornhub on the TV (with pornhub.com.css). One stop per video: the title is text, not a second
// link; no hover previews (a video per focused tile, memory the Pi doesn't have).
tv.each('ul.videoList .vidTitleWrapper a, ul.videoList .underThumb a', (a) => {
  a.removeAttribute('href')
  a.tabIndex = -1
})
tv.each('ul.videoList a[data-webm], ul.videoList .js-videoPreview', (a) => {
  a.removeAttribute('data-webm')
  a.classList.remove('js-videoPreview', 'webm-videoPreview', 'js-flipbookOn')
})
// The remote's stops: the player, who uploaded it, its performers and tags, every video, "Continue to video", whatever loads more; and up top
// home (logo), search and the category chips. Nothing else.
tv.nav(['.playerWrapper', '.categoryTags .usernameWrapper a', '.categoryTags .tags a',
        'ul.videoList > li[id^="v"] a.imageLink', 'a.js-continueBtn',
        '.pagination a', 'a.loadMoreBtn', '[class*="loadMore"] a', 'button[class*="loadMore"]'].join(','),
       ['#phubLogo', '#openSearch', '.bottomNav a'].join(','))
// a list starts on its first video; a watch page on the player
tv.onPage(/^\/(?!view_video)/, () => tv.focusFirst('ul.videoList > li[id^="v"] a.imageLink'))
tv.onPage(/^\/view_video/, () => tv.focusFirst('.playerWrapper'))
tv.onPage(/^\/interstitial/, () => tv.focusFirst('a.js-continueBtn'))
// Search: the header's search button does nothing here (its handler never binds: 2026-10-27, not
// even for a real tap), so we open the search box ourselves and focus it — the keyboard follows,
// and its Done is Enter in the site's own search form.
tv.each('#openSearch', (b) => b.addEventListener('click', () => {
  const box = document.getElementById('searchSection')
  const field = document.getElementById('search_text')
  if (!box || !field) return
  box.style.setProperty('display', 'block', 'important')
  setTimeout(() => field.focus(), 50)
}, true))
