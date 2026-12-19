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

-- Phase M (additive only: new tables, never ALTER existing ones)
-- plan type; a plan without a row here is a 'dedup' plan. kind in dedup | cull (| file, Phase M3)
CREATE TABLE IF NOT EXISTS plan_kind (
  plan_id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'dedup');
-- junk triage signals per photo/video (cottage/triage.py); recomputed when the file's size/mtime change.
-- score 0-100 = likelihood of junk; reasons = JSON list of the rules that fired; sig_json = raw signals
-- (rescoring needs no file access); tags = ',tag1,tag2,' for the UI tabs; faces NULL = not detected
CREATE TABLE IF NOT EXISTS triage (
  file_id INTEGER PRIMARY KEY, source TEXT, score INTEGER, faces INTEGER, face_area REAL, reasons TEXT,
  model_version TEXT, at REAL, size INTEGER, mtime_ns INTEGER, tags TEXT, sig_json TEXT);
CREATE INDEX IF NOT EXISTS ix_triage_score ON triage(score);
CREATE INDEX IF NOT EXISTS ix_triage_source ON triage(source, score);
-- the owner's draft selection on the Triage page, and files the owner marked 'not junk'
CREATE TABLE IF NOT EXISTS triage_selection (file_id INTEGER PRIMARY KEY, added REAL);
CREATE TABLE IF NOT EXISTS triage_keep (file_id INTEGER PRIMARY KEY, at REAL);

-- Phase M3 filing plans (plan_kind 'file'; additive only). One row per content group's representative (the
-- file that is copied into <master>/<year>/): proposed year (auto_year from a reliable capture date, year =
-- effective year incl. the owner's choice; NULL = needs a date), destination relpath (inside the master
-- location), copies = files in the group (the others are quarantined as role dup_of_filed).
CREATE TABLE IF NOT EXISTS file_plan_items (
  plan_id TEXT NOT NULL, file_id INTEGER NOT NULL, group_hash TEXT NOT NULL, capture_dt TEXT, date_source TEXT,
  auto_year INTEGER, year INTEGER, year_set INTEGER NOT NULL DEFAULT 0, excluded INTEGER NOT NULL DEFAULT 0,
  dest_relpath TEXT, copies INTEGER, size INTEGER, PRIMARY KEY(plan_id, file_id));
CREATE INDEX IF NOT EXISTS ix_file_plan_items_year ON file_plan_items(plan_id, year);
-- the copy a filing plan made in the master (status copying | copied | failed | removed | kept)
CREATE TABLE IF NOT EXISTS file_copies (
  plan_id TEXT NOT NULL, file_id INTEGER NOT NULL, group_hash TEXT NOT NULL, tmp_path TEXT, master_path TEXT,
  master_relpath TEXT, master_file_id INTEGER, size INTEGER, mtime_ns INTEGER, full_hash TEXT,
  status TEXT NOT NULL, message TEXT, at REAL, PRIMARY KEY(plan_id, file_id));
CREATE INDEX IF NOT EXISTS ix_file_copies_group ON file_copies(plan_id, group_hash);
"""


def plan_kind(con: sqlite3.Connection, plan_id: str) -> str:
    """'dedup' (default), 'cull' or 'file'. Works on catalogues created before Phase M."""
    try:
        r = con.execute("SELECT kind FROM plan_kind WHERE plan_id=?", (plan_id,)).fetchone()
    except sqlite3.OperationalError:  # read-only connection on a catalogue without the table
        return "dedup"
    return r[0] if r else "dedup"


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
