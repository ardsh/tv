# The Agent as Operator

The system assumes its most frequent skilled operator is an agent — Claude,
running on the Pi itself (Claude Code over SSH today; a resident agent loop
tomorrow). This is not an integration bolted on top; it is a design constraint
as binding as the RAM budget. A system an agent can fully perceive and safely
act on is also, not coincidentally, a system a human can debug at 2 a.m.

## Legibility rules

1. **One call to see everything.** `tv status -j` / `GET /status` returns the
   complete world. An agent never assembles state from five places.
2. **A subject fits in a context window.** tvd is a package of small modules in
   layers: each imports only from those before it (`tvd/__init__.py` lists them).
   The agent can read one whole, reason about it, and patch it in place. A
   circle between modules must justify itself.
3. **Files over databases.** Every piece of state is a small, pretty-printed
   JSON file with an obvious name. `Read` is the query language.
4. **The event log is the memory.** `events.ndjson` — one JSON object per
   line: `{"at":…,"event":"fetch.added","hash":…,"why":"user picked #1"}`.
   Append-only, greppable, honest. "What happened last night?" is one grep.
5. **Every action is a verb with a JSON answer.** No interactive prompts, no
   TUIs, no state that only exists in a browser session. Exit codes mean
   things.
6. **Idempotent and bounded.** `play` twice is once; `grab` of an existing
   hash is a no-op; deletes are confined by `realpath` to `/media/tv`. The
   worst mistake an agent can make is bounded to that directory.
7. **Self-describing home.** `/media/tv/CLAUDE.md` on the Pi states what the
   box is, the verbs, the file map, and the house rules — so any future
   session lands oriented, with zero archaeology.

## What the agent is *for*

The phone page covers button-pushing. The agent covers judgment:

- **The concierge.** "Put on the next Severance" · "something short and light"
  · "find that documentary Dad mentioned" → find → sources → grab → play,
  narrated in one sentence. Taste comes from `marks.json` + `events.ndjson` —
  the household's actual history, not a recommender model.
- **The librarian.** Disk pressure → propose deletions from watched-and-
  finished items; verify fetched files actually play (`ffprobe`); fix names;
  hunt better subtitles for whatever stuttered last night.
- **The mechanic.** A fetch stalled at 99 %, mpv dropped frames, the TV didn't
  wake on CEC: the agent reads `/status`, the event log, and `journalctl`,
  and — because rule 2 holds — can read tvd itself, propose the patch, apply
  it, and restart the unit. The system is small enough to be *repaired by its
  own operator*, which is the real answer to running a server with no
  sysadmin attached.
- **The night shift.** A nightly `claude -p` cron: refresh trackers, prune
  dead fetches, verify state files parse, one-line report appended to the log.

## Guardrails

The agent obeys the same walls as everyone else: mutations only under
`/media/tv`, no torrent grabs without an explicit human ask recorded in the
event ("why" field), TV power actions only in response to a person. The API is
LAN/ZeroTier-only — mpv's IPC and tvd trust their network, so the network
stays private, as it is today.
