"""tvd, the Pi TV's daemon: find, fetch, play, remember.

  base                  paths, state files, the log, settings; `box` (the running parts) and `live` (news)
  text keys             names, times, languages; key codes
  network system        internet, Wi-Fi, who may talk to us; memory, power
  hotspot               the Pi's own Wi-Fi, for giving it yours from a phone
  disks links library   what there is to watch
  titles catalog subs   what it's called, where it can be had, its subtitles
  later                 the watchlist; new episodes
  files fetcher         moving, deleting, downloading
  sound player          speakers; mpv: play, remember, recover
  qr posters menu apps  what the TV shows besides films
  screen cec            the TV itself: its size, its remote
  server stream api     the phone's side: HTTP, films over it, every route
  main                  puts it together, what a person waits for first

A module imports only from the ones above it. What's running finds the rest through `box`."""
