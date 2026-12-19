import os
import sqlite3

import blake3
import pytest

from cottage import apply as apply_mod
from cottage.apply import apply_plan, undo_plan
from cottage.config import Config
from cottage.db import connect
from cottage.plan import make_plan
from cottage.report import write_report


@pytest.fixture
def env(tmp_path, monkeypatch):
    roots = {n: tmp_path / n for n in ("ref", "nas", "t1", "t2")}
    for r in roots.values():
        r.mkdir()
    toml = tmp_path / "c.toml"
    toml.write_text(f'''
[settings]
db = "{(tmp_path / 'data' / 'c.db').as_posix()}"
prefer_path_patterns = ["*\\\\Organised\\\\*"]
[[location]]
name = "REF"
root = "{str(roots['ref']).replace(chr(92), chr(92) * 2)}"
role = "reference"
[[location]]
name = "NAS"
root = "{str(roots['nas']).replace(chr(92), chr(92) * 2)}"
role = "reference"
media_reference = true
[[location]]
name = "T1"
root = "{str(roots['t1']).replace(chr(92), chr(92) * 2)}"
role = "target"
protected_paths = ["Keep"]
[[location]]
name = "T2"
root = "{str(roots['t2']).replace(chr(92), chr(92) * 2)}"
role = "target"
[kinds]
image = [".jpg"]
document = [".txt"]
''')
    cfg = Config(toml)
    cfg.db_path = str(tmp_path / "data" / "c.db")
    con = connect(cfg.db_path)
    # quarantine must stay inside tmp_path
    monkeypatch.setattr(apply_mod, "_volume_root", lambda p: str(tmp_path / "vol"))
    monkeypatch.setattr(apply_mod, "_full_hash", lambda p: blake3.blake3(open(p, "rb").read()).hexdigest())
    return tmp_path, roots, cfg, con


def add(con, roots, loc, rel, data, kind="document"):
    p = roots[loc.lower() if loc.lower() in roots else {"REF": "ref", "NAS": "nas", "T1": "t1", "T2": "t2"}[loc]] / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    st = p.stat()
    h = blake3.blake3(data).hexdigest()
    cur = con.execute(
        "INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, hashed_mtime_ns) "
        "VALUES (?,?,?,?,?,?,?,?,?)", (loc, rel, p.name, p.suffix, kind, len(data), st.st_mtime_ns, h, st.st_mtime_ns))
    con.commit()
    return cur.lastrowid, p


def roles(con, pid):
    return {(r["location"], r["relpath"]): r["role"] for r in con.execute(
        "SELECT f.location, f.relpath, p.role FROM plan_items p JOIN files f ON f.id=p.file_id WHERE p.plan_id=?", (pid,))}


def test_keepers_and_flow(env):
    tmp, roots, cfg, con = env
    # group A: reference beats targets
    add(con, roots, "REF", "a.txt", b"AAAA")
    add(con, roots, "T1", "x\\a.txt", b"AAAA")
    # group B: media_reference beats plain reference for images
    add(con, roots, "REF", "b.jpg", b"BBBB", "image")
    add(con, roots, "NAS", "pics\\b.jpg", b"BBBB", "image")
    add(con, roots, "T2", "b.jpg", b"BBBB", "image")
    # group C: copy marker loses
    add(con, roots, "T1", "c - Copy.txt", b"CCCC")
    add(con, roots, "T1", "c.txt", b"CCCC")
    # group D: protected is keeper, never dup
    add(con, roots, "T1", "Keep\\d.txt", b"DDDD")
    add(con, roots, "T2", "d.txt", b"DDDD")
    # group E: only reference copies -> no group (no target)
    add(con, roots, "REF", "e1.txt", b"EEEE")
    add(con, roots, "NAS", "e2.txt", b"EEEE")
    # group F: target-only, prefers organised folder
    add(con, roots, "T2", "misc\\f.txt", b"FFFF")
    add(con, roots, "T2", "Organised\\f.txt", b"FFFF")

    pid = make_plan(cfg, con, None, "t")
    r = roles(con, pid)
    assert r[("REF", "a.txt")] == "keep" and r[("T1", "x\\a.txt")] == "dup"
    assert r[("NAS", "pics\\b.jpg")] == "keep" and r[("REF", "b.jpg")] == "reference_dup"
    assert r[("T2", "b.jpg")] == "dup"
    assert r[("T1", "c.txt")] == "keep" and r[("T1", "c - Copy.txt")] == "dup"
    assert r[("T1", "Keep\\d.txt")] == "keep" and r[("T2", "d.txt")] == "dup"
    assert ("REF", "e1.txt") not in r
    assert r[("T2", "Organised\\f.txt")] == "keep" and r[("T2", "misc\\f.txt")] == "dup"
    assert all(v != "dup" for k, v in r.items() if k == ("T1", "Keep\\d.txt"))

    html = write_report(cfg, con, pid)
    assert os.path.exists(html)
    assert os.path.exists(os.path.join(os.path.dirname(html), "duplicates.csv"))
    assert "Duplicate plan" in open(html, encoding="utf-8").read()

    # dry-run changes nothing
    apply_plan(cfg, con, pid, dry_run=True)
    assert con.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "draft"
    assert (roots["t1"] / "c - Copy.txt").exists()

    # modify one planned dup after planning -> skipped
    (roots["t2"] / "misc" / "f.txt").write_bytes(b"CHANGED!")
    # missing keeper -> skipped (c.txt is keeper of c - Copy)
    (roots["t1"] / "c.txt").unlink()

    apply_plan(cfg, con, pid)
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "applied"
    st = {os.path.basename(a["src"]) + "|" + a["src"][-12:]: a["status"] for a in con.execute("SELECT * FROM actions")}
    moved = {a["src"] for a in con.execute("SELECT * FROM actions WHERE status='moved'")}
    assert str(roots["t1"] / "x" / "a.txt") in moved
    assert str(roots["t2"] / "b.jpg") in moved
    assert str(roots["t2"] / "d.txt") in moved
    assert str(roots["t1"] / "c - Copy.txt") not in moved  # keeper missing
    assert str(roots["t2"] / "misc" / "f.txt") not in moved  # hash mismatch
    assert (roots["t2"] / "misc" / "f.txt").read_bytes() == b"CHANGED!"
    # reference / protected untouched
    assert (roots["ref"] / "b.jpg").exists() and (roots["t1"] / "Keep" / "d.txt").exists()
    q = tmp / "vol" / "_CO_Quarantine" / pid / "T1" / "x" / "a.txt"
    assert q.read_bytes() == b"AAAA"
    assert os.path.exists(os.path.join(tmp, "data", "plans", pid, "manifest.csv"))
    assert not (roots["t1"] / "x" / "a.txt").exists()
    assert con.execute("SELECT missing FROM files WHERE relpath='x\\a.txt'").fetchone()[0] == 1

    # re-apply refuses
    n = con.execute("SELECT COUNT(*) FROM actions").fetchone()[0]
    apply_plan(cfg, con, pid)
    assert con.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == n

    undo_plan(cfg, con, pid)
    assert (roots["t1"] / "x" / "a.txt").read_bytes() == b"AAAA"
    assert (roots["t2"] / "b.jpg").read_bytes() == b"BBBB"
    assert (roots["t2"] / "d.txt").read_bytes() == b"DDDD"
    assert con.execute("SELECT missing FROM files WHERE relpath='x\\a.txt'").fetchone()[0] == 0
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "undone"
    assert not (tmp / "vol" / "_CO_Quarantine").exists()


def test_limit_makes_partial(env):
    tmp, roots, cfg, con = env
    add(con, roots, "REF", "a.txt", b"AAAA")
    add(con, roots, "T1", "a1.txt", b"AAAA")
    add(con, roots, "T1", "a2.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    apply_plan(cfg, con, pid, limit=1)
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "partial"
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 1
    # resuming a partial plan moves the remaining dup and does not re-attempt the already-moved one
    apply_plan(cfg, con, pid)
    assert con.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 2
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "applied"
    undo_plan(cfg, con, pid)
    assert (roots["t1"] / "a1.txt").exists() and (roots["t1"] / "a2.txt").exists()


def test_bundle_folders_left_in_place(env):
    tmp, roots, cfg, con = env
    add(con, roots, "REF", "Photos\\a.jpg", b"AAA", "image")
    add(con, roots, "T1", "Pics\\a.jpg", b"AAA", "image")
    add(con, roots, "T2", "App\\res\\a.jpg", b"AAA", "image")
    add(con, roots, "T2", "App\\res\\tool.dll", b"dll-bytes", "other")
    pid = make_plan(cfg, con, ["image"], "bundle")
    r = roles(con, pid)
    assert r[("T1", "Pics\\a.jpg")] == "dup"
    assert r[("T2", "App\\res\\a.jpg")] == "bundle_skip"
    write_report(cfg, con, pid)
    apply_plan(cfg, con, pid)
    assert (roots["t2"] / "App" / "res" / "a.jpg").exists()
    assert not (roots["t1"] / "Pics" / "a.jpg").exists()


def test_bundle_paths_pattern(env):
    tmp, roots, cfg, con = env
    cfg.bundle_paths = ["*tnav*\\*"]
    add(con, roots, "REF", "x.jpg", b"BBB", "image")
    add(con, roots, "T2", "TNavigator\\TNav 25.2\\tutorials\\DATA\\Map.jpg", b"BBB", "image")
    add(con, roots, "T2", "Photos\\Map.jpg", b"BBB", "image")
    r = roles(con, make_plan(cfg, con, ["image"], "bp"))
    assert r[("T2", "TNavigator\\TNav 25.2\\tutorials\\DATA\\Map.jpg")] == "bundle_skip"
    assert r[("T2", "Photos\\Map.jpg")] == "dup"


def test_saved_web_page_folder(env):
    tmp, roots, cfg, con = env
    add(con, roots, "REF", "y.jpg", b"CCC", "image")
    add(con, roots, "T2", "Docs\\Paper.htm", b"<html>", "other")
    add(con, roots, "T2", "Docs\\Paper_files\\image01.jpg", b"CCC", "image")
    r = roles(con, make_plan(cfg, con, ["image"], "web"))
    assert r[("T2", "Docs\\Paper_files\\image01.jpg")] == "bundle_skip"
