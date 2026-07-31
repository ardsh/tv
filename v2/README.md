# v2 — unfinished rewrite (not deployed)

A skeleton for replacing `catalog/` with a typed, persistent service: Fastify + zod +
better-sqlite3 on the API side (`src/`), React + Vite + zustand on the front end (`web/`),
a reconciler worker polling service health, and a player RPC adapter pointed at the host
play agent.

Status: compiles and boots, but it is **not wired into `docker-compose.yml`** and implements
only a slice of what `catalog/server.js` does (health, player commands, play). The shipped
app is still `catalog/`; nothing here is used at runtime.

```sh
cd v2 && npm install && npm run dev     # API on :7678
npm --prefix web install && npm --prefix web run dev
```

Two things to fix before it goes anywhere: the default port `7678` collides with the VLC RC
interface the play agent uses, and the SQLite file defaults to `/data/tvhub.sqlite`, which is
mounted read-only in the catalog container.
