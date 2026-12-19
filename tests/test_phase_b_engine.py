"""Phase B engine: schema migration, plan adjustments, parallel verify, restore selected, purge, cancel.
Temp folders and temp catalogues only."""
import json
import os
import sqlite3
import threading
import time

import pytest

from cottage import adjust
from cottage import apply as apply_mod
from cottage.apply import PlanError, apply_plan, purge_quarantine, restore_actions, undo_plan
from cottage.db import connect
from cottage.plan import make_plan
from cottage.report import write_report

# db.SCHEMA exactly as it was before Phase B (the real catalogue was created with this).
OLD_SCHEMA = """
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
"""
OLD_TABLES = ("scans", "files", "media", "errors", "plans", "plan_items", "actions")


def _snapshot(path):
    c = sqlite3.connect(path)
    out = {}
    for t in OLD_TABLES:
        out[t] = (c.execute(f"PRAGMA table_info({t})").fetchall(), c.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall())
    out["_master"] = c.execute("SELECT type, name, sql FROM sqlite_master WHERE tbl_name IN (%s) ORDER BY name"
                               % ",".join("?" * len(OLD_TABLES)), OLD_TABLES).fetchall()
    c.close()
    return out


def test_migration_is_additive_on_old_schema(tmp_path):
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(OLD_SCHEMA)
    c.execute("INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, hashed_mtime_ns) "
              "VALUES ('T1','a\\b.jpg','b.jpg','.jpg','image',10,5,'h',5)")
    c.execute("INSERT INTO plans VALUES ('20261219-104335', 1.5, '{\"groups\": 1}', 'applied')")
    c.execute("INSERT INTO plan_items VALUES ('20261219-104335', 'h', 1, 'dup', 'r')")
    c.execute("INSERT INTO actions(plan_id, file_id, src, dst, full_hash, status, message, at) "
              "VALUES ('20261219-104335', 1, 's', 'd', 'h', 'moved', '', 2.5)")
    c.execute("INSERT INTO scans(location, started) VALUES ('T1', 1)")
    c.commit()
    c.close()
    before = _snapshot(db)
    for _ in range(2):  # idempotent
        con = connect(str(db))
        con.close()
    assert _snapshot(db) == before
    c = sqlite3.connect(db)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"plan_overrides", "plan_items_base", "jobs"} <= names
    c.close()


# ---------------------------------------------------------------------------------------------- fixtures
@pytest.fixture
def env(web_env):
    tmp, roots, cfg, con, add = web_env
    cfg.quarantine_days = 7
    return tmp, roots, cfg, con, add


def _roles(con, pid):
    return {r["file_id"]: r["role"] for r in con.execute("SELECT file_id, role FROM plan_items WHERE plan_id=?", (pid,))}


def _scope(con, pid):
    return json.loads(con.execute("SELECT scope_json FROM plans WHERE id=?", (pid,)).fetchone()[0])


def _status(con, pid):
    return con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0]


# ---------------------------------------------------------------------------------------------- 1a overrides
def test_skip_group_and_folder(env):
    tmp, roots, cfg, con, add = env
    add("REF", "a.txt", b"AAAA")
    a1, ha, _ = add("T1", "Old\\Sub\\a.txt", b"AAAA")
    add("REF", "b.txt", b"BBBBB")
    b1, hb, _ = add("T1", "Old\\b.txt", b"BBBBB")
    b2, _, _ = add("T2", "Old\\b.txt", b"BBBBB")
    add("REF", "c.txt", b"CCCCCC")
    c1, hc, _ = add("T1", "Older\\c.txt", b"CCCCCC")  # 'Older' must not match folder 'Old'
    pid = make_plan(cfg, con, None, None)
    assert _scope(con, pid)["reclaimable_bytes"] == 4 + 5 + 5 + 6

    oid = adjust.skip_group(cfg, con, pid, hb)
    r = _roles(con, pid)
    assert r[b1] == "skipped" and r[b2] == "skipped" and r[a1] == "dup"
    assert _scope(con, pid)["reclaimable_bytes"] == 4 + 6
    with pytest.raises(PlanError):
        adjust.skip_group(cfg, con, pid, hb)  # already skipped
    with pytest.raises(PlanError):
        adjust.skip_group(cfg, con, pid, "f" * 64)  # not in plan

    adjust.skip_folder(cfg, con, pid, "T1", str(roots["t1"]) + "\\Old")  # full path accepted
    r = _roles(con, pid)
    assert r[a1] == "skipped" and r[c1] == "dup"
    sc = _scope(con, pid)
    assert sc["reclaimable_bytes"] == 6 and sc["counts"]["skipped"] == 3 and sc["overrides"] == 2
    with pytest.raises(PlanError):
        adjust.skip_folder(cfg, con, pid, "T1", "Nowhere")

    adjust.remove_override(cfg, con, pid, oid)
    r = _roles(con, pid)
    assert r[b1] == "skipped" and r[b2] == "dup"  # b1 is still under T1\Old
    assert "skipped by adjustments" in open(write_report(cfg, con, pid), encoding="utf-8").read()

    apply_plan(cfg, con, pid)
    assert (roots["t1"] / "Old" / "Sub" / "a.txt").exists() and (roots["t1"] / "Old" / "b.txt").exists()
    assert not (roots["t2"] / "Old" / "b.txt").exists() and not (roots["t1"] / "Older" / "c.txt").exists()
    # refused once the plan has actions
    with pytest.raises(PlanError):
        adjust.skip_group(cfg, con, pid, hc)
    with pytest.raises(PlanError):
        adjust.remove_override(cfg, con, pid, 2)


def test_keep_file_rules(env):
    tmp, roots, cfg, con, add = env
    # group 1: target-only; planned keeper t1\a.txt, chosen keeper t2\copy.txt
    k1, h1, _ = add("T1", "a.txt", b"AAAA")
    d1, _, _ = add("T2", "x\\a - Copy.txt", b"AAAA")
    # group 2: reference keeper; choose a target copy -> reference becomes reference_dup, others stay dup
    r2, h2, _ = add("REF", "b.txt", b"BBBB")
    t2a, _, _ = add("T1", "b.txt", b"BBBB")
    t2b, _, _ = add("T2", "b.txt", b"BBBB")
    pid = make_plan(cfg, con, None, None)
    r = _roles(con, pid)
    assert r[k1] == "keep" and r[d1] == "dup" and r[r2] == "keep"

    with pytest.raises(PlanError):
        adjust.keep_file(cfg, con, pid, k1)  # already keeper
    with pytest.raises(PlanError):
        adjust.keep_file(cfg, con, pid, 99999)  # not in plan
    adjust.keep_file(cfg, con, pid, d1)
    r = _roles(con, pid)
    assert r[d1] == "keep" and r[k1] == "dup"
    o2 = adjust.keep_file(cfg, con, pid, t2a)
    r = _roles(con, pid)
    assert r[t2a] == "keep" and r[r2] == "reference_dup" and r[t2b] == "dup"
    assert _scope(con, pid)["reclaimable_bytes"] == 8
    # a second choice for the same group replaces the first
    adjust.keep_file(cfg, con, pid, t2b)
    r = _roles(con, pid)
    assert r[t2b] == "keep" and r[t2a] == "dup"
    assert [o["file_id"] for o in adjust.list_overrides(con, pid) if o["group_hash"] == h2] == [t2b]

    apply_plan(cfg, con, pid)
    assert not (roots["t1"] / "a.txt").exists() and (roots["t2"] / "x" / "a - Copy.txt").exists()
    assert (roots["ref"] / "b.txt").exists() and (roots["t2"] / "b.txt").exists()
    assert not (roots["t1"] / "b.txt").exists()
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 2


def test_adjust_refused_unless_draft(env):
    tmp, roots, cfg, con, add = env
    add("REF", "a.txt", b"AAAA")
    _, h, _ = add("T1", "a.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    con.execute("UPDATE plans SET status='superseded' WHERE id=?", (pid,))
    con.commit()
    with pytest.raises(PlanError):
        adjust.skip_group(cfg, con, pid, h)
    assert not con.in_transaction


# ---------------------------------------------------------------------------------------------- 1b parallel verify
def _many(add, n=24):
    for i in range(n):
        data = f"content-{i}".encode() * (i + 1)
        add("REF", f"r\\{i}.txt", data)
        add("T1", f"a\\{i}.txt", data)
        if i % 3 == 0:
            add("T2", f"b\\{i}.txt", data)


def test_parallel_verify_matches_serial(env, capsys):
    tmp, roots, cfg, con, add = env
    _many(add)
    pid = make_plan(cfg, con, None, None)
    cfg.threads_per_root = 1
    capsys.readouterr()
    apply_plan(cfg, con, pid, dry_run=True)
    serial = capsys.readouterr().out
    cfg.threads_per_root = 8
    apply_plan(cfg, con, pid, dry_run=True)
    assert capsys.readouterr().out == serial
    assert serial.count("would move") == 33

    orig = (roots["t1"] / "a" / "5.txt").read_bytes()
    mod = bytes([orig[0] ^ 1]) + orig[1:]  # same size, different content
    (roots["t1"] / "a" / "5.txt").write_bytes(mod)
    apply_plan(cfg, con, pid)
    acts = con.execute("SELECT file_id, status, message FROM actions ORDER BY id").fetchall()
    assert [a["file_id"] for a in acts] == sorted(a["file_id"] for a in acts)  # deterministic order
    st = {a["status"] for a in acts}
    assert st == {"moved", "skipped"}
    sk = [a for a in acts if a["status"] == "skipped"]
    assert len(sk) == 1 and "source hash mismatch" in sk[0]["message"]
    assert (roots["t1"] / "a" / "5.txt").read_bytes() == mod
    assert _status(con, pid) == "applied"


def test_stale_prefetch_hint_is_not_trusted(env, monkeypatch):
    tmp, roots, cfg, con, add = env
    add("REF", "a.txt", b"AAAA")
    add("T1", "a.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    # a hint with a wrong hash whose stat signature does not match must be recomputed, not trusted
    monkeypatch.setattr(apply_mod._Verifier, "prefetch", lambda self, src, size, keeper: ("0" * 64, (1, 1)))
    apply_plan(cfg, con, pid)
    assert con.execute("SELECT status FROM actions").fetchone()[0] == "moved"


# ---------------------------------------------------------------------------------------------- 1e cancel
class _CancelAfter:
    """Event whose is_set() turns true after n checks (apply checks once per file)."""

    def __init__(self, n):
        self.n, self.calls = n, 0

    def is_set(self):
        self.calls += 1
        return self.calls > self.n


def test_cancel_apply_then_resume(env):
    tmp, roots, cfg, con, add = env
    _many(add, 9)
    pid = make_plan(cfg, con, None, None)
    total = con.execute("SELECT COUNT(*) FROM plan_items WHERE plan_id=? AND role='dup'", (pid,)).fetchone()[0]
    apply_plan(cfg, con, pid, cancel=_CancelAfter(4))
    assert _status(con, pid) == "partial"
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 4
    apply_plan(cfg, con, pid)
    assert _status(con, pid) == "applied"
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == total
    ev = threading.Event()
    ev.set()
    undo_plan(cfg, con, pid, cancel=ev)  # cancelled before the first file: nothing restored
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == total


def test_cancel_hash_stage(env, monkeypatch):
    from cottage import hashing
    tmp, roots, cfg, con, add = env
    ev = threading.Event()
    ev.set()
    items = [(1, "T1", "x", 1, 1)]
    hashing._run_stage(cfg, con, "partial", items, cancel=ev)  # nothing submitted, returns cleanly


# ---------------------------------------------------------------------------------------------- 1c restore
def test_restore_selected_by_ids_and_folder(env):
    tmp, roots, cfg, con, add = env
    add("REF", "a.txt", b"AAAA")
    add("T1", "One\\a.txt", b"AAAA")
    add("REF", "b.txt", b"BBBB")
    add("T1", "Two\\b.txt", b"BBBB")
    add("T2", "Two\\b.txt", b"BBBB")
    pid = make_plan(cfg, con, None, None)
    with pytest.raises(PlanError):
        restore_actions(cfg, con, pid, action_ids=[1])  # draft: never applied
    apply_plan(cfg, con, pid)
    acts = {os.path.relpath(a["src"], tmp): a["id"] for a in con.execute("SELECT * FROM actions")}
    res = restore_actions(cfg, con, pid, action_ids=[acts[os.path.join("t1", "One", "a.txt")]])
    assert res["restored"] == 1 and (roots["t1"] / "One" / "a.txt").exists()
    assert _status(con, pid) == "partial"
    with pytest.raises(PlanError):
        restore_actions(cfg, con, pid)  # nothing selected
    with pytest.raises(PlanError):
        restore_actions(cfg, con, pid, folder_prefix="")
    # folder: matches the folder and below, case-insensitive, not siblings with the same prefix
    res = restore_actions(cfg, con, pid, folder_prefix=str(roots["t1"]).upper() + "\\TWO\\")
    assert res["restored"] == 1 and (roots["t1"] / "Two" / "b.txt").exists()
    assert not (roots["t2"] / "Two" / "b.txt").exists()
    assert _status(con, pid) == "partial"
    restore_actions(cfg, con, pid, folder_prefix=str(roots["t2"]))
    assert _status(con, pid) == "undone"
    assert not (tmp / "vol" / "_CO_Quarantine").exists()


# ---------------------------------------------------------------------------------------------- 1d purge
def _applied(env, n=3):
    tmp, roots, cfg, con, add = env
    keepers = []
    for i in range(n):
        data = f"payload-{i}".encode() * 10
        keepers.append(add("REF", f"k{i}.txt", data)[2])
        add("T1", f"D\\f{i}.txt", data)
    pid = make_plan(cfg, con, None, None)
    apply_plan(cfg, con, pid)
    return pid, keepers


def _all_files(root):
    return sorted(os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs)


def test_purge_refusals(env):
    tmp, roots, cfg, con, add = env
    add("REF", "a.txt", b"AAAA")
    add("T1", "a.txt", b"AAAA")
    draft = make_plan(cfg, con, None, None)
    with pytest.raises(PlanError):
        purge_quarantine(cfg, con, draft, confirm=draft, min_age_days=0)  # draft
    pid, _ = _applied(env)
    for bad in (None, "", "nope", draft):
        with pytest.raises(PlanError):
            purge_quarantine(cfg, con, pid, confirm=bad, min_age_days=0)
    with pytest.raises(PlanError, match="available on"):
        purge_quarantine(cfg, con, pid, confirm=pid)  # default 7 days: too young
    with pytest.raises(PlanError):
        purge_quarantine(cfg, con, pid, confirm=pid, location="NOPE", min_age_days=0)
    assert con.execute("SELECT COUNT(*) FROM actions WHERE plan_id=? AND status='moved'", (pid,)).fetchone()[0] == 4


def test_purge_checks_and_deletes_only_quarantine(env):
    tmp, roots, cfg, con, add = env
    pid, keepers = _applied(env, 5)
    acts = con.execute("SELECT * FROM actions WHERE plan_id=? ORDER BY id", (pid,)).fetchall()
    # 0: keeper missing; 1: keeper changed (other content, same size, new mtime); 2: keeper touched only
    keepers[0].rename(keepers[0].with_suffix(".bak"))
    data1 = keepers[1].read_bytes()
    keepers[1].write_bytes(data1[::-1])
    os.utime(keepers[1], ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    os.utime(keepers[2], ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    # 3: action tampered to point OUTSIDE quarantine at a same-size file -> must never be deleted
    outside = tmp / "outside.txt"
    outside.write_bytes(b"x" * os.path.getsize(acts[3]["dst"]))
    con.execute("UPDATE actions SET dst=? WHERE id=?", (str(outside), acts[3]["id"]))
    con.commit()
    before = set(_all_files(tmp))

    res = purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert res["purged"] == 2 and res["failed"] == 3
    st = {a["id"]: (a["status"], a["message"]) for a in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    assert st[acts[0]["id"]][0] == "moved" and "kept copy missing" in st[acts[0]["id"]][1]
    assert st[acts[1]["id"]][0] == "moved" and "hash differs" in st[acts[1]["id"]][1]
    assert st[acts[2]["id"]][0] == "purged"
    assert st[acts[3]["id"]][0] == "moved" and "not inside" in st[acts[3]["id"]][1]
    assert st[acts[4]["id"]][0] == "purged"
    assert outside.exists()
    gone = before - set(_all_files(tmp))
    gone = {g for g in gone if not g.endswith("purge.csv")}
    assert len(gone) == 2 and all(g.startswith(os.path.join("vol", "_CO_Quarantine", pid)) for g in gone)
    rows = open(tmp / "data" / "plans" / pid / "purge.csv", encoding="utf-8").read().splitlines()
    assert rows[0].startswith("action_id") and len(rows) == 6
    assert sum(1 for r in rows if ",purged," in r) == 2


def test_purge_all_prunes_and_location_filter(env):
    tmp, roots, cfg, con, add = env
    pid, _ = _applied(env, 2)
    data = b"t2-only" * 3
    add("REF", "z.txt", data)
    assert purge_quarantine(cfg, con, pid, confirm=pid, location="T2", min_age_days=0)["purged"] == 0
    res = purge_quarantine(cfg, con, pid, confirm=pid, location="T1", min_age_days=0)
    assert res["purged"] == 2 and sum(res["freed"].values()) > 0
    assert not (tmp / "vol" / "_CO_Quarantine").exists()
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='purged'").fetchone()[0] == 2
    assert (roots["ref"] / "k0.txt").exists() and (roots["ref"] / "k1.txt").exists()
    # undo afterwards finds nothing to move back, and nothing breaks
    undo_plan(cfg, con, pid)


def test_in_plan_quarantine_paths():
    f = apply_mod._in_plan_quarantine
    assert f("E:\\_CO_Quarantine\\P1\\T1\\a.jpg", "P1")
    assert f("\\\\srv\\e$\\_co_quarantine\\P1\\T1\\a.jpg", "P1")
    assert not f("E:\\_CO_Quarantine\\P2\\T1\\a.jpg", "P1")
    assert not f("E:\\_CO_Quarantine\\P1\\", "P1")
    assert not f("E:\\_CO_Quarantine\\P1\\..\\..\\x.jpg", "P1")
    assert not f("E:\\Photos\\a.jpg", "P1")
    assert not f("E:\\_CO_Quarantine\\P1\\T1\\_CO_Quarantine\\P1\\a", "P1")
