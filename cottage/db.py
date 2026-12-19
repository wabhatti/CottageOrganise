"""SQLite catalogue schema and connection. Shared contract — change with care."""
from __future__ import annotations

import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY, location TEXT NOT NULL, started REAL NOT NULL, finished REAL,
  files_seen INTEGER DEFAULT 0, bytes_seen INTEGER DEFAULT 0, status TEXT DEFAULT 'running');

CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY, location TEXT NOT NULL, relpath TEXT NOT NULL, name TEXT NOT NULL,
  ext TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
  ctime_ns INTEGER, first_seen_scan INTEGER, last_seen_scan INTEGER, missing INTEGER DEFAULT 0,
  partial_hash TEXT, full_hash TEXT, hashed_mtime_ns INTEGER,
  UNIQUE(location, relpath));
CREATE INDEX IF NOT EXISTS ix_files_size ON files(size);
CREATE INDEX IF NOT EXISTS ix_files_partial ON files(size, partial_hash);
CREATE INDEX IF NOT EXISTS ix_files_full ON files(full_hash);
CREATE INDEX IF NOT EXISTS ix_files_kind ON files(kind);
CREATE INDEX IF NOT EXISTS ix_files_loc ON files(location);

CREATE TABLE IF NOT EXISTS media (
  file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
  capture_dt TEXT, date_source TEXT, make TEXT, model TEXT, width INTEGER, height INTEGER,
  duration_s REAL, orientation INTEGER, raw_json TEXT, read_mtime_ns INTEGER);

CREATE TABLE IF NOT EXISTS errors (
  id INTEGER PRIMARY KEY, scan_id INTEGER, location TEXT, relpath TEXT, stage TEXT,
  message TEXT, at REAL);

CREATE TABLE IF NOT EXISTS plans (
  id TEXT PRIMARY KEY, created REAL NOT NULL, scope_json TEXT, status TEXT NOT NULL DEFAULT 'draft');

CREATE TABLE IF NOT EXISTS plan_items (
  plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE, group_hash TEXT NOT NULL,
  file_id INTEGER NOT NULL REFERENCES files(id), role TEXT NOT NULL, reason TEXT,
  PRIMARY KEY(plan_id, file_id));
CREATE INDEX IF NOT EXISTS ix_plan_items_group ON plan_items(plan_id, group_hash);

CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, file_id INTEGER NOT NULL, src TEXT NOT NULL,
  dst TEXT NOT NULL, full_hash TEXT, status TEXT NOT NULL, message TEXT, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_actions_plan ON actions(plan_id);

-- Phase B (additive only: new tables, never ALTER existing ones)
-- plan adjustments; op in skip_group | skip_folder | keep_file
CREATE TABLE IF NOT EXISTS plan_overrides (
  id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, op TEXT NOT NULL, group_hash TEXT, location TEXT,
  folder TEXT, file_id INTEGER, note TEXT, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_plan_overrides_plan ON plan_overrides(plan_id);
-- the plan's roles as `cottage plan` made them, saved before the first adjustment (overrides are re-applied on it)
CREATE TABLE IF NOT EXISTS plan_items_base (
  plan_id TEXT NOT NULL, group_hash TEXT NOT NULL, file_id INTEGER NOT NULL, role TEXT NOT NULL, reason TEXT,
  PRIMARY KEY(plan_id, file_id));
-- background jobs run by the app (cottage/jobs.py); status queued|running|done|failed|cancelled
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, args_json TEXT, status TEXT NOT NULL, started REAL, ended REAL,
  log_path TEXT, summary TEXT);
"""


def connect(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path, timeout=60, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con


def log_error(con: sqlite3.Connection, scan_id, location, relpath, stage, message) -> None:
    con.execute(
        "INSERT INTO errors(scan_id, location, relpath, stage, message, at) VALUES (?,?,?,?,?,?)",
        (scan_id, location, relpath, stage, str(message)[:500], time.time()),
    )
