import Database from "better-sqlite3";
import { mkdirSync } from "node:fs";
import { dirname } from "node:path";

export type Db = Database.Database;

export function openDb(filename: string): Db {
  mkdirSync(dirname(filename), { recursive: true });
  const db = new Database(filename);
  db.pragma("journal_mode = WAL");
  db.pragma("foreign_keys = ON");
  db.pragma("busy_timeout = 5000");
  db.exec(`
    CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS watch_progress (
      media_key TEXT PRIMARY KEY, media_type TEXT NOT NULL, imdb_id TEXT, season INTEGER, episode INTEGER,
      file_path TEXT, title TEXT NOT NULL, poster TEXT, position REAL NOT NULL DEFAULT 0, duration REAL,
      watched INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS downloads (
      id TEXT PRIMARY KEY, torrent_hash TEXT UNIQUE, media_type TEXT NOT NULL, imdb_id TEXT,
      season INTEGER, episode INTEGER, selected_file_index INTEGER, title TEXT NOT NULL,
      provider TEXT NOT NULL, state TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0,
      save_path TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
      idempotency_key TEXT UNIQUE, attempts INTEGER NOT NULL DEFAULT 0, run_after TEXT NOT NULL,
      lease_until TEXT, last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS service_health (
      service TEXT PRIMARY KEY, status TEXT NOT NULL, latency_ms INTEGER, detail TEXT,
      checked_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(state, run_after);
    CREATE INDEX IF NOT EXISTS progress_recent ON watch_progress(updated_at DESC);
  `);
  return db;
}

export function now(): string { return new Date().toISOString(); }
