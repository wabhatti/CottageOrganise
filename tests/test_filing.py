"""Phase M3: filing unique photos/videos into the media master. Temp folders/catalogues only."""
import os

import blake3
import pytest

from cottage import apply as apply_mod
from cottage import filing
from cottage.apply import PlanError, apply_plan, purge_quarantine, restore_actions, undo_plan
from cottage.config import Config
from cottage.cull import make_cull_plan
from cottage.db import connect, plan_kind
from cottage.filing import adjust_plan, make_file_plan


def _esc(p):
    return str(p).replace("\\", "\\\\")


@pytest.fixture
def fenv(tmp_path, monkeypatch):
    roots = {n: tmp_path / n for n in ("ref", "f", "t1")}
    for r in roots.values():
        r.mkdir()
    (roots["f"] / "Organised" / "Pics").mkdir(parents=True)
    toml = tmp_path / "c.toml"
    toml.write_text(f'''
[settings]
db = "{(tmp_path / 'data' / 'c.db').as_posix()}"
[media]
kinds = ["image", "video"]
master = {{ location = "F", path = "Organised\\\\Pics" }}
[[location]]
name = "REF"
root = "{_esc(roots['ref'])}"
role = "reference"
[[location]]
name = "F"
root = "{_esc(roots['f'])}"
role = "target"
[[location]]
name = "T1"
root = "{_esc(roots['t1'])}"
role = "target"
protected_paths = ["Keep"]
[kinds]
image = [".jpg", ".png"]
video = [".mp4"]
document = [".txt", ".exe"]
''')
    cfg = Config(toml)
    cfg.db_path = str(tmp_path / "data" / "c.db")
    con = connect(cfg.db_path)
    monkeypatch.setattr(apply_mod, "_volume_root", lambda p: str(tmp_path / "vol"))
    monkeypatch.setattr(apply_mod, "_full_hash", lambda p: blake3.blake3(open(p, "rb").read()).hexdigest())
    key = {"REF": "ref", "F": "f", "T1": "t1"}

    def add(loc, rel, data, kind="image", hashed=False, date=None, src="EXIF"):
        p = roots[key[loc]] / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        st = p.stat()
        h = blake3.blake3(data).hexdigest() if hashed else None
        cur = con.execute(
            "INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, hashed_mtime_ns) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (loc, rel, p.name, p.suffix.lower(), kind, len(data), st.st_mtime_ns, h,
                                           st.st_mtime_ns if hashed else None))
        fid = cur.lastrowid
        if date:
            con.execute("INSERT INTO media(file_id, capture_dt, date_source, read_mtime_ns) VALUES (?,?,?,?)",
                        (fid, date, src, st.st_mtime_ns))
        con.commit()
        return fid, p

    return tmp_path, roots, cfg, con, add


def _roles(con, pid):
    return {r["file_id"]: r["role"] for r in con.execute("SELECT file_id, role FROM plan_items WHERE plan_id=?", (pid,))}


def _fpi(con, pid):
    return {r["file_id"]: dict(r) for r in con.execute("SELECT * FROM file_plan_items WHERE plan_id=?", (pid,))}


def _tree(root):
    """{relpath: (size, mtime_ns, bytes)} of every file below root."""
    out = {}
    for dp, _dn, fn in os.walk(root):
        for n in fn:
            p = os.path.join(dp, n)
            st = os.stat(p)
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns, open(p, "rb").read())
    return out


def _scenario(fenv):
    tmp, roots, cfg, con, add = fenv
    ids = {}
    ids["m"], _ = add("F", "Organised\\Pics\\2015\\c.jpg", b"MASTER-C" * 10, date="2015-01-01 10:00:00")
    ids["m2"], _ = add("F", "Organised\\Pics\\old\\x.jpg", b"in-master" * 7)
    ids["in_master"], _ = add("T1", "a\\dupofmaster.jpg", b"in-master" * 7)          # same content as m2
    ids["b1"], _ = add("T1", "pics\\b.jpg", b"BBBB" * 50, date="2012-05-01 12:00:00")
    ids["b2"], _ = add("REF", "x\\y\\b - copy.jpg", b"BBBB" * 50)                       # same as b1: dup_of_filed
    ids["c"], _ = add("T1", "pics\\c.jpg", b"C" * 333, date="2015-06-01 08:00:00", src="filename")
    ids["d"], _ = add("T1", "pics\\d.jpg", b"D" * 444)                                    # no metadata
    ids["e"], _ = add("T1", "2009\\e.jpg", b"E" * 555, date="2009-01-01 00:00:00", src="folder")
    ids["fut"], _ = add("T1", "pics\\fut.jpg", b"F" * 666, date="2099-01-01 00:00:00")
    ids["keep"], _ = add("T1", "Keep\\k.jpg", b"K" * 77, date="2010-01-01 00:00:00")      # protected path
    ids["sel"], _ = add("T1", "pics\\sel.jpg", b"S" * 88, date="2011-01-01 00:00:00")     # triage selection
    ids["doc"], _ = add("T1", "pics\\notes.txt", b"T" * 99, kind="document")
    ids["app"], _ = add("T1", "app\\icon.png", b"I" * 111, date="2011-01-01 00:00:00")
    add("T1", "app\\setup.exe", b"X" * 12, kind="document")                               # bundle folder
    ids["v"], _ = add("T1", "vid\\clip.mp4", b"V" * 1000, kind="video", date="2020-02-02 02:02:02", src="QuickTime")
    con.execute("INSERT INTO triage_selection(file_id, added) VALUES (?, 0)", (ids["sel"],))
    con.commit()
    return ids


# ---------------------------------------------------------------------------------------------- build
def test_build_plan_candidates_groups_dates(fenv):
    tmp, roots, cfg, con, add = fenv
    ids = _scenario(fenv)
    pid = make_file_plan(cfg, con)
    assert plan_kind(con, pid) == "file"
    r = _roles(con, pid)
    for k in ("m", "m2", "in_master", "keep", "sel", "doc", "app"):
        assert ids[k] not in r, k
    assert r[ids["b1"]] == "file" and r[ids["b2"]] == "dup_of_filed"   # T1 copy is the best (no copy marker)
    assert r[ids["c"]] == "file" and r[ids["v"]] == "file"
    assert r[ids["d"]] == "needs_date" and r[ids["e"]] == "needs_date" and r[ids["fut"]] == "needs_date"
    f = _fpi(con, pid)
    assert f[ids["b1"]]["dest_relpath"] == "Organised\\Pics\\2012\\b.jpg"
    assert f[ids["c"]]["dest_relpath"] == "Organised\\Pics\\2015\\c (2).jpg"   # 2015\c.jpg exists in the master
    assert f[ids["c"]]["date_source"] == "filename"
    assert f[ids["v"]]["dest_relpath"] == "Organised\\Pics\\2020\\clip.mp4"
    assert f[ids["e"]]["year"] is None and f[ids["e"]]["capture_dt"].startswith("2009")   # suggestion kept
    assert f[ids["b1"]]["copies"] == 2
    # the colliding candidates and master files were hashed during the build
    h = con.execute("SELECT full_hash FROM files WHERE id=?", (ids["b2"],)).fetchone()[0]
    assert h == blake3.blake3(b"BBBB" * 50).hexdigest()
    assert con.execute("SELECT full_hash FROM files WHERE id=?", (ids["m2"],)).fetchone()[0]
    # a file in a live cull plan is not a candidate
    pid2 = make_cull_plan(cfg, con, [ids["c"]])
    pid3 = make_file_plan(cfg, con)
    assert ids["c"] not in _roles(con, pid3)
    assert pid2


def test_same_name_twice_in_one_year_gets_numbered(fenv):
    tmp, roots, cfg, con, add = fenv
    a, _ = add("T1", "one\\IMG_1.jpg", b"1" * 10, date="2014-01-01 00:00:00")
    b, _ = add("T1", "two\\IMG_1.jpg", b"2" * 11, date="2014-02-01 00:00:00")
    pid = make_file_plan(cfg, con)
    f = _fpi(con, pid)
    assert f[a]["dest_relpath"].endswith("2014\\IMG_1.jpg")
    assert f[b]["dest_relpath"].endswith("2014\\IMG_1 (2).jpg")


# ---------------------------------------------------------------------------------------------- apply
def test_apply_copy_verify_quarantine_and_master_untouched(fenv):
    tmp, roots, cfg, con, add = fenv
    ids = _scenario(fenv)
    master = roots["f"] / "Organised" / "Pics"
    before = _tree(master)
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid)
    after = _tree(master)
    for k, v in before.items():                       # existing master files never touched
        assert after[k] == v
    new = set(after) - set(before)
    assert new == {"2012\\b.jpg", "2015\\c (2).jpg", "2020\\clip.mp4"}
    assert after["2012\\b.jpg"][2] == b"BBBB" * 50
    assert after["2020\\clip.mp4"][1] == os.stat(tmp / "vol" / "_CO_Quarantine" / pid / "T1" / "vid" / "clip.mp4").st_mtime_ns
    assert not any(n.startswith(".co_tmp_") for n in after)
    # sources (and the identical REF copy) are in quarantine; needs-date files stay where they are
    assert not (roots["t1"] / "pics" / "b.jpg").exists() and not (roots["ref"] / "x" / "y" / "b - copy.jpg").exists()
    assert (tmp / "vol" / "_CO_Quarantine" / pid / "REF" / "x" / "y" / "b - copy.jpg").exists()
    assert (roots["t1"] / "pics" / "d.jpg").exists()
    acts = {r["file_id"]: dict(r) for r in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    assert acts[ids["b1"]]["status"] == "moved" and "filed as" in acts[ids["b1"]]["message"]
    assert acts[ids["b2"]]["status"] == "moved" and acts[ids["b2"]]["full_hash"] == blake3.blake3(b"BBBB" * 50).hexdigest()
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "applied"
    # the master copy is catalogued (with its metadata) so later plans know the content is in the master
    row = con.execute("SELECT * FROM files WHERE location='F' AND relpath=?", ("Organised\\Pics\\2012\\b.jpg",)).fetchone()
    assert row["full_hash"] == blake3.blake3(b"BBBB" * 50).hexdigest() and row["missing"] == 0
    assert con.execute("SELECT capture_dt FROM media WHERE file_id=?", (row["id"],)).fetchone()[0].startswith("2012")
    assert cfg.role_of("F", row["relpath"], "image") == "media_master"
    # a new filing plan finds nothing more to file except the undated files
    pid2 = make_file_plan(cfg, con)
    assert set(_roles(con, pid2).values()) == {"needs_date"}


def test_hash_mismatch_on_copy(fenv, monkeypatch):
    tmp, roots, cfg, con, add = fenv
    fid, p = add("T1", "pics\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    real = filing._copy_data

    def bad_copy(src, tmp_):
        h = real(src, tmp_)
        with open(tmp_, "r+b") as fh:
            fh.write(b"Z")
        return h

    monkeypatch.setattr(filing, "_copy_data", bad_copy)
    apply_plan(cfg, con, pid)
    assert p.read_bytes() == b"A" * 100                          # source untouched
    assert not (roots["f"] / "Organised" / "Pics" / "2016").exists() or \
        not os.listdir(roots["f"] / "Organised" / "Pics" / "2016")   # no temp, no final file
    a = con.execute("SELECT status, message FROM actions WHERE plan_id=?", (pid,)).fetchone()
    assert a["status"] == "failed" and "hash mismatch" in a["message"]
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "partial"
    assert con.execute("SELECT status FROM file_copies WHERE plan_id=?", (pid,)).fetchone()[0] == "failed"
    # a later run with a good copy succeeds
    monkeypatch.setattr(filing, "_copy_data", real)
    apply_plan(cfg, con, pid)
    assert (roots["f"] / "Organised" / "Pics" / "2016" / "a.jpg").read_bytes() == b"A" * 100


def test_destination_appears_after_planning(fenv):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    b, pb = add("T1", "p\\b.jpg", b"B" * 101, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    d = roots["f"] / "Organised" / "Pics" / "2016"
    d.mkdir()
    (d / "a.jpg").write_bytes(b"someone else's photo")        # different content: next free name
    (d / "b.jpg").write_bytes(b"B" * 101)                      # same content: not filed (duplicate)
    other = (d / "a.jpg").stat().st_mtime_ns
    apply_plan(cfg, con, pid)
    assert (d / "a.jpg").read_bytes() == b"someone else's photo" and (d / "a.jpg").stat().st_mtime_ns == other
    assert (d / "a (2).jpg").read_bytes() == b"A" * 100
    assert not (d / "b (2).jpg").exists() and pb.exists()
    msg = con.execute("SELECT message FROM actions WHERE plan_id=? AND file_id=?", (pid, b)).fetchone()[0]
    assert "identical file already in the master" in msg


def test_leftover_temp_file_is_replaced(fenv):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    d = roots["f"] / "Organised" / "Pics" / "2016"
    d.mkdir()
    (d / f".co_tmp_{pid}_{a}").write_bytes(b"half a copy")
    apply_plan(cfg, con, pid)
    assert sorted(os.listdir(d)) == ["a.jpg"]


def test_resume_with_limit_and_cancel(fenv):
    tmp, roots, cfg, con, add = fenv
    ids = _scenario(fenv)
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid, limit=1)
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "partial"
    apply_plan(cfg, con, pid)
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "applied"
    assert con.execute("SELECT COUNT(*) FROM actions WHERE plan_id=? AND status='moved'", (pid,)).fetchone()[0] == 4


def test_dry_run_writes_nothing(fenv):
    tmp, roots, cfg, con, add = fenv
    _scenario(fenv)
    pid = make_file_plan(cfg, con)
    trees = {k: _tree(v) for k, v in roots.items()}
    q = lambda: (con.execute("SELECT COUNT(*) FROM actions").fetchone()[0],
                 con.execute("SELECT COUNT(*) FROM file_copies").fetchone()[0],
                 con.execute("SELECT COUNT(*), MAX(id) FROM files").fetchone()[:],
                 con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0])
    db_before = q()
    apply_plan(cfg, con, pid, dry_run=True)
    assert {k: _tree(v) for k, v in roots.items()} == trees
    assert not (tmp / "vol").exists()
    assert not (tmp / "data" / "plans" / pid).exists()
    assert q() == db_before


# ---------------------------------------------------------------------------------------------- restore / purge
def test_undo_removes_unchanged_copy(fenv):
    tmp, roots, cfg, con, add = fenv
    ids = _scenario(fenv)
    master = roots["f"] / "Organised" / "Pics"
    before = _tree(master)
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid)
    undo_plan(cfg, con, pid)
    assert _tree(master) == before                      # every copy this plan made is gone again
    assert (roots["t1"] / "pics" / "b.jpg").read_bytes() == b"BBBB" * 50
    assert (roots["ref"] / "x" / "y" / "b - copy.jpg").exists()
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "undone"
    assert {r[0] for r in con.execute("SELECT status FROM file_copies WHERE plan_id=?", (pid,))} == {"removed"}
    assert con.execute("SELECT missing FROM files WHERE location='F' AND relpath=?",
                       ("Organised\\Pics\\2012\\b.jpg",)).fetchone()[0] == 1


def test_restore_keeps_changed_copy_and_copy_still_needed(fenv):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    b1, _ = add("T1", "p\\b.jpg", b"B" * 101, date="2016-01-01 00:00:00")
    b2, _ = add("T1", "q\\b - copy.jpg", b"B" * 101)
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid)
    d = roots["f"] / "Organised" / "Pics" / "2016"
    (d / "a.jpg").write_bytes(b"edited by the owner!" * 5)   # same size, different content
    acts = {r["file_id"]: r["id"] for r in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    restore_actions(cfg, con, pid, action_ids=[acts[a], acts[b1]])
    assert pa.read_bytes() == b"A" * 100
    assert (d / "a.jpg").read_bytes() == b"edited by the owner!" * 5      # changed: kept
    assert (d / "b.jpg").exists()                                         # b's other copy still quarantined: kept
    assert (roots["t1"] / "p" / "b.jpg").exists()
    rows = {r["file_id"]: r["message"] for r in con.execute("SELECT * FROM file_copies WHERE plan_id=?", (pid,))}
    assert "content changed" in rows[a] and "still in quarantine" in rows[b1]


def test_purge_file_plan(fenv):
    tmp, roots, cfg, con, add = fenv
    _scenario(fenv)
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid)
    d = roots["f"] / "Organised" / "Pics"
    (d / "2020" / "clip.mp4").write_bytes(b"W" * 1000)        # master copy changed: its original is not purged
    r = purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert r["purged"] == 3 and r["failed"] == 1
    q = tmp / "vol" / "_CO_Quarantine" / pid
    assert (q / "T1" / "vid" / "clip.mp4").exists() and not (q / "T1" / "pics" / "b.jpg").exists()
    assert (d / "2012" / "b.jpg").read_bytes() == b"BBBB" * 50
    with pytest.raises(PlanError):
        purge_quarantine(cfg, con, pid, confirm="nope", min_age_days=0)


# ---------------------------------------------------------------------------------------------- adjust
def test_adjust_year_exclude_include_folder(fenv):
    tmp, roots, cfg, con, add = fenv
    ids = _scenario(fenv)
    pid = make_file_plan(cfg, con)
    adjust_plan(cfg, con, pid, "set_year", file_ids=[ids["d"]], year=2013)
    f = _fpi(con, pid)
    assert _roles(con, pid)[ids["d"]] == "file" and f[ids["d"]]["dest_relpath"] == "Organised\\Pics\\2013\\d.jpg"
    adjust_plan(cfg, con, pid, "accept_suggested", file_ids=[ids["e"], ids["fut"]])
    f = _fpi(con, pid)
    assert f[ids["e"]]["year"] == 2009 and f[ids["fut"]]["year"] is None    # 2099 is out of range
    adjust_plan(cfg, con, pid, "exclude", file_ids=[ids["b2"]])             # any copy excludes the group
    r = _roles(con, pid)
    assert r[ids["b1"]] == "excluded" and r[ids["b2"]] == "excluded"
    adjust_plan(cfg, con, pid, "include", file_ids=[ids["b1"]])
    assert _roles(con, pid)[ids["b2"]] == "dup_of_filed"
    adjust_plan(cfg, con, pid, "exclude_folder", location="REF", folder="x")  # group with a copy there
    assert _roles(con, pid)[ids["b1"]] == "excluded"
    adjust_plan(cfg, con, pid, "set_year_folder", location="T1", folder=str(roots["t1"] / "pics"), year=2001)
    f = _fpi(con, pid)
    assert f[ids["c"]]["year"] == 2001 and f[ids["c"]]["dest_relpath"].endswith("2001\\c.jpg")
    adjust_plan(cfg, con, pid, "clear_year", file_ids=[ids["c"]])
    assert _fpi(con, pid)[ids["c"]]["year"] == 2015
    with pytest.raises(PlanError):
        adjust_plan(cfg, con, pid, "set_year", file_ids=[ids["d"]], year=1969)
    with pytest.raises(PlanError):
        adjust_plan(cfg, con, pid, "set_year_folder", location="T1", folder="", year=2001)
    apply_plan(cfg, con, pid, limit=1)
    with pytest.raises(PlanError):
        adjust_plan(cfg, con, pid, "set_year", file_ids=[ids["d"]], year=2013)


# ---------------------------------------------------------------------------------------------- schema
def test_migration_adds_filing_tables(tmp_path):
    import sqlite3
    from test_phase_b_engine import OLD_SCHEMA
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript(OLD_SCHEMA)
    c.execute("INSERT INTO plans VALUES ('p1', 1.5, '{}', 'applied')")
    c.commit()
    c.close()
    con = connect(str(db))
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"plan_kind", "triage", "file_plan_items", "file_copies"} <= names
    assert plan_kind(con, "p1") == "dedup"
    con.close()
    con = connect(str(db))  # idempotent
    con.close()


# ---------------------------------------------------------------------------------------------- web
@pytest.fixture
def fsite(fenv):
    from fastapi.testclient import TestClient
    from cottage.web import data
    from cottage.web.app import create_app
    tmp, roots, cfg, con, add = fenv
    data.clear_caches()
    cfg.quarantine_days = 0
    ids = _scenario(fenv)
    app = create_app(cfg, testing=True)
    c = TestClient(app, follow_redirects=False)
    yield tmp, roots, cfg, con, app, c, ids
    app.state.runner.stop()
    app.state.ui.close()


def test_filing_web_flow_and_security(fsite):
    import re
    from test_web_controls import finish, job_id, snapshot
    tmp, roots, cfg, con, app, c, ids = fsite
    r = c.get("/filing")
    assert r.status_code == 200 and "No filing plan yet" in r.text
    tok = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    assert c.post("/filing/build", data={"name": "x"}).status_code == 403
    assert c.post("/filing/build", data={"csrf": "bad"}).status_code == 403
    assert c.post("/filing/build", data={"csrf": tok}, headers={"origin": "http://evil.example"}).status_code == 403
    d, text = finish(app, c, job_id(c.post("/filing/build", data={"csrf": tok, "name": "first"})))
    assert d["status"] == "done", text
    pid = re.search(r"plan (\S+) created", d["summary"]).group(1)
    before = snapshot(cfg.db_path)
    for url in ("/filing", f"/filing?plan={pid}", f"/filing?plan={pid}&tab=needs", f"/filing?plan={pid}&tab=excluded",
                f"/filing?plan={pid}&tab=filed", f"/filing?plan={pid}&tab=file&year=2012&loc=T1&q=pics&page=9",
                f"/filing?plan={pid}&tab=bogus", f"/plans/{pid}", f"/plans/{pid}/folders", "/plans", "/", f"/plans/{pid}?role=file"):
        r = c.get(url)
        assert r.status_code == 200, (url, r.text[:300])
    assert snapshot(cfg.db_path) == before  # GETs never write
    assert c.get("/filing?plan=nope").status_code == 404
    page = c.get(f"/filing?plan={pid}").text
    assert "2012\\b.jpg" in page and "&amp;middot;" not in page
    assert "needs a date" in c.get(f"/filing?plan={pid}&tab=needs").text
    url = f"/filing/{pid}/adjust"
    back = f"/filing?plan={pid}&tab=needs"
    assert c.post(url, data={"op": "set_year", "ids": str(ids["d"]), "year": "2013"}).status_code == 403
    assert c.post(url, data={"csrf": tok, "op": "set_year", "ids": str(ids["d"]), "year": "2013"},
                  headers={"origin": "http://evil.example"}).status_code == 403
    assert c.post(url, data={"csrf": tok, "op": "bogus", "ids": "1"}).status_code == 400
    assert c.post(url, data={"csrf": tok, "op": "set_year", "ids": str(ids["d"])}).status_code == 400
    assert c.post(url, data={"csrf": tok, "op": "exclude"}).status_code == 400
    assert c.post(url, data={"csrf": tok, "op": "set_year", "ids": str(ids["d"]), "year": "1900"}).status_code == 409
    r = c.post(url, data={"csrf": tok, "op": "set_year", "ids": str(ids["d"]), "year": "2013", "back": back})
    assert r.status_code == 303 and r.headers["location"] == back
    r = c.post(url, data={"csrf": tok, "op": "exclude", "ids": str(ids["v"]), "back": "//evil.example/x"})
    assert r.status_code == 303 and r.headers["location"].startswith("/filing?plan=")
    roles = _roles(con, pid)
    assert roles[ids["d"]] == "file" and roles[ids["v"]] == "excluded"
    r = c.post(url, data={"csrf": tok, "op": "exclude_folder", "location": "T1", "folder": "2009"})
    assert r.status_code == 303 and _roles(con, pid)[ids["e"]] == "excluded"
    assert "<h1>Filing plan" in c.get(f"/plans/{pid}").text
    # dry run + apply through the plan page; the plan can no longer be adjusted afterwards
    d, _ = finish(app, c, job_id(c.post(f"/plans/{pid}/dry-run", data={"csrf": tok})))
    assert d["status"] == "done"
    d, text = finish(app, c, job_id(c.post(f"/plans/{pid}/apply", data={"csrf": tok})))
    assert d["status"] == "done", text
    assert (roots["f"] / "Organised" / "Pics" / "2013" / "d.jpg").exists()
    assert not (roots["f"] / "Organised" / "Pics" / "2020").exists()
    assert "2013\\d.jpg" in c.get(f"/filing?plan={pid}&tab=filed").text
    assert c.post(url, data={"csrf": tok, "op": "include", "ids": str(ids["v"])}).status_code == 409
    # undo through the quarantine page removes the copies again
    d, text = finish(app, c, job_id(c.post(f"/quarantine/{pid}/undo", data={"csrf": tok})))
    assert d["status"] == "done", text
    assert not (roots["f"] / "Organised" / "Pics" / "2013" / "d.jpg").exists()
    assert (roots["t1"] / "pics" / "d.jpg").exists()


# ---------------------------------------------------------------------------------------------- review (M3 safety)
@pytest.mark.parametrize("bad", ["..\\x.jpg", "CON.jpg", "nul", "a.jpg:evil", "trail.jpg.", "trail.jpg ",
                                 ".co_tmp_x_1", "a?.jpg"])
def test_unsafe_destination_name_is_never_created(fenv, bad):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    con.execute("UPDATE file_plan_items SET dest_relpath=? WHERE plan_id=?", (f"Organised\\Pics\\2016\\{bad}", pid))
    con.commit()
    apply_plan(cfg, con, pid)
    assert pa.read_bytes() == b"A" * 100
    assert not (roots["f"] / "Organised" / "Pics" / "2016").exists()
    assert con.execute("SELECT status FROM actions WHERE plan_id=?", (pid,)).fetchone()[0] == "skipped"


def test_year_out_of_range_in_destination_is_refused(fenv):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    con.execute("UPDATE file_plan_items SET year=1800, dest_relpath='Organised\\Pics\\1800\\a.jpg' WHERE plan_id=?",
                (pid,))
    con.commit()
    apply_plan(cfg, con, pid)
    assert pa.exists() and not (roots["f"] / "Organised" / "Pics" / "1800").exists()
    assert filing.safe_name("IMG_0001 (2).JPG") and not filing.safe_name("COM1.txt")


def test_source_rewritten_in_place_during_copy_is_not_quarantined(fenv, monkeypatch):
    """Same-size write that keeps the mtime (racy stat): the original is re-hashed before it is quarantined."""
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    real = filing._copy_data

    def copy_then_rewrite(src, tmp_):
        h = real(src, tmp_)
        st = os.stat(pa)
        pa.write_bytes(b"Q" * 100)
        os.utime(pa, ns=(st.st_atime_ns, st.st_mtime_ns))
        return h

    monkeypatch.setattr(filing, "_copy_data", copy_then_rewrite)
    apply_plan(cfg, con, pid)
    assert pa.read_bytes() == b"Q" * 100                                   # not moved to quarantine
    assert (roots["f"] / "Organised" / "Pics" / "2016" / "a.jpg").read_bytes() == b"A" * 100
    assert con.execute("SELECT COUNT(*) FROM actions WHERE plan_id=? AND status='moved'", (pid,)).fetchone()[0] == 0


def test_purge_refuses_quarantined_file_changed_in_quarantine(fenv):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid)
    q = tmp / "vol" / "_CO_Quarantine" / pid / "T1" / "p" / "a.jpg"
    q.write_bytes(b"N" * 100)
    os.utime(q, ns=(1, 10**18))
    r = purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert r["purged"] == 0 and q.read_bytes() == b"N" * 100


def test_undo_keeps_master_copy_when_restored_original_differs(fenv):
    tmp, roots, cfg, con, add = fenv
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    apply_plan(cfg, con, pid)
    q = tmp / "vol" / "_CO_Quarantine" / pid / "T1" / "p" / "a.jpg"
    q.write_bytes(b"X" * 100)                                             # damaged while in quarantine
    undo_plan(cfg, con, pid)
    assert pa.read_bytes() == b"X" * 100
    assert (roots["f"] / "Organised" / "Pics" / "2016" / "a.jpg").read_bytes() == b"A" * 100   # only good copy kept
    msg = con.execute("SELECT message FROM file_copies WHERE plan_id=?", (pid,)).fetchone()[0]
    assert "differs" in msg


def test_name_of_quarantined_master_file_is_not_reused(fenv):
    tmp, roots, cfg, con, add = fenv
    m, pm = add("F", "Organised\\Pics\\2016\\a.jpg", b"OLD" * 30, date="2016-01-01 00:00:00")
    cid = make_cull_plan(cfg, con, [m], None)
    apply_plan(cfg, con, cid)
    assert not pm.exists()
    a, pa = add("T1", "p\\a.jpg", b"A" * 100, date="2016-01-01 00:00:00")
    pid = make_file_plan(cfg, con)
    assert _fpi(con, pid)[a]["dest_relpath"].endswith("2016\\a (2).jpg")
    con.execute("UPDATE file_plan_items SET dest_relpath='Organised\\Pics\\2016\\a.jpg' WHERE plan_id=?", (pid,))
    con.commit()                                                          # apply re-checks too
    apply_plan(cfg, con, pid)
    d = roots["f"] / "Organised" / "Pics" / "2016"
    assert (d / "a (2).jpg").read_bytes() == b"A" * 100 and not (d / "a.jpg").exists()
    undo_plan(cfg, con, cid)                                              # the culled master file can come back
    assert pm.read_bytes() == b"OLD" * 30
