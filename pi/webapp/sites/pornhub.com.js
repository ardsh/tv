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
// The remote's stops: home (logo), search, the category chips, the player, every video, and
// whatever loads more. Nothing else.
tv.nav(['#phubLogo', '#openSearch', '.bottomNav a', '.playerWrapper',
        'ul.videoList > li[id^="v"] a.imageLink',
        '.pagination a', 'a.loadMoreBtn', '[class*="loadMore"] a', 'button[class*="loadMore"]'].join(','))
// a list starts on its first video; a watch page on the player
tv.onPage(/^\/(?!view_video)/, () => tv.focusFirst('ul.videoList > li[id^="v"] a.imageLink'))
tv.onPage(/^\/view_video/, () => tv.focusFirst('.playerWrapper'))
