"""Phase B safety review regressions: purge path checks, racy pre-hash hints, crash recovery, aliased files,
web host allow-list, job argument validation, worker robustness. Temp folders and temp catalogues only."""
import _winapi
import os
import time

import pytest
from fastapi.testclient import TestClient

from cottage import adjust, jobs
from cottage import apply as apply_mod
from cottage.apply import PlanError, apply_plan, purge_quarantine, undo_plan
from cottage.jobs import JobRunner
from cottage.plan import make_plan
from cottage.web import data
from cottage.web.app import create_app

HOUR_NS = 3600 * 10**9


def _applied(env, n=3):
    tmp, roots, cfg, con, add = env
    keepers = []
    for i in range(n):
        d = f"payload-{i}".encode() * 10  # same size for every i < 10
        keepers.append(add("REF", f"k{i}.txt", d)[2])
        add("T1", f"D\\f{i}.txt", d)
    pid = make_plan(cfg, con, None, None)
    apply_plan(cfg, con, pid)
    return pid, keepers


def _acts(con, pid):
    return con.execute("SELECT * FROM actions WHERE plan_id=? ORDER BY id", (pid,)).fetchall()


# ---------------------------------------------------------------------------------------------- purge paths
def test_in_plan_quarantine_rejects_forward_slash_and_prefixes():
    f = apply_mod._in_plan_quarantine
    assert f("E:\\_CO_Quarantine\\P1\\T1\\a.jpg", "P1")
    assert not f("E:\\_CO_Quarantine\\P1\\T1/../../../Photos/a.jpg", "P1")  # abspath would resolve the '/..'
    assert not f("E:\\_CO_Quarantine\\P1\\T1\\a/b.jpg", "P1")
    assert not f("\\\\?\\E:\\_CO_Quarantine\\P1\\T1\\a.jpg", "P1")
    assert not f("E:\\_CO_Quarantine\\P1\\T1\\\\a.jpg", "P1")


def test_purge_refuses_through_junction(web_env):
    tmp, roots, cfg, con, add = web_env
    pid, _ = _applied(web_env)
    qd = tmp / "vol" / "_CO_Quarantine" / pid / "T1" / "D"
    victim = tmp / "victim"  # real user files with the same names and sizes
    victim.mkdir()
    for p in qd.iterdir():
        (victim / p.name).write_bytes(b"u" * p.stat().st_size)
    qd.rename(qd.with_name("D_aside"))
    _winapi.CreateJunction(str(victim), str(qd))
    res = purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert res["purged"] == 0 and res["failed"] == 3
    assert len(list(victim.iterdir())) == 3
    assert all("junction" in a["message"] and a["status"] == "moved" for a in _acts(con, pid))


def test_purge_refuses_dst_not_where_apply_put_it(web_env):
    tmp, roots, cfg, con, add = web_env
    pid, keepers = _applied(web_env)
    acts = _acts(con, pid)
    keepers[1].unlink()  # group 1 has lost its kept copy: its quarantined file is now the only copy
    # action 0 (keeper fine) tampered to point at group 1's quarantined file (same size)
    con.execute("UPDATE actions SET dst=? WHERE id=?", (acts[1]["dst"], acts[0]["id"]))
    con.commit()
    purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert os.path.exists(acts[1]["dst"])
    st = {a["id"]: a for a in _acts(con, pid)}
    assert st[acts[0]["id"]]["status"] == "moved" and "where apply put" in st[acts[0]["id"]]["message"]
    assert st[acts[1]["id"]]["status"] == "moved"


def test_interrupted_purge_is_recorded_on_next_run(web_env, monkeypatch):
    tmp, roots, cfg, con, add = web_env
    pid, _ = _applied(web_env, 2)
    real = os.remove
    calls = []

    def remove_then_die(p, *a, **k):
        real(p, *a, **k)
        calls.append(p)
        if len(calls) == 1:
            raise KeyboardInterrupt  # process stops right after the delete, before it is recorded

    monkeypatch.setattr(os, "remove", remove_then_die)
    with pytest.raises(KeyboardInterrupt):
        purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    first = _acts(con, pid)[0]
    assert first["status"] == "moved" and not os.path.exists(first["dst"])
    res = purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert res["purged"] == 2 and res["failed"] == 0
    assert {a["status"] for a in _acts(con, pid)} == {"purged"}
    rows = open(tmp / "data" / "plans" / pid / "purge.csv", encoding="utf-8").read().splitlines()
    assert sum(1 for r in rows if ",purged," in r) == 2


# ---------------------------------------------------------------------------------------------- apply verify
def test_racy_prefetch_hint_is_not_trusted(web_env, monkeypatch):
    """A same-size write inside the same mtime tick (FAT 2 s, coarse SMB) after the ahead-of-time hash must
    still be caught: hints for recently modified files are re-hashed right before the move."""
    tmp, roots, cfg, con, add = web_env
    add("REF", "a.txt", b"AAAA")
    _, _, src = add("T1", "a.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    orig = apply_mod._Verifier.prefetch

    def prefetch_then_modify(self, s, size, keeper):
        res = orig(self, s, size, keeper)
        st = os.stat(s)
        with open(s, "r+b") as fh:
            fh.write(b"Z")
        os.utime(s, ns=(st.st_atime_ns, st.st_mtime_ns))  # same tick: size and mtime unchanged
        return res

    monkeypatch.setattr(apply_mod._Verifier, "prefetch", prefetch_then_modify)
    apply_plan(cfg, con, pid)
    a = con.execute("SELECT status, message FROM actions").fetchone()
    assert a["status"] == "skipped" and "source hash mismatch" in a["message"]
    assert src.read_bytes() == b"ZAAA"


def test_prefetch_trusts_only_old_mtimes(web_env):
    tmp, roots, cfg, con, add = web_env
    _, _, kp = add("REF", "a.txt", b"AAAA")
    _, _, src = add("T1", "a.txt", b"AAAA")
    keeper = {"location": "REF", "relpath": "a.txt", "size": 4, "mtime_ns": kp.stat().st_mtime_ns}
    ver = apply_mod._Verifier(cfg, 1)
    assert ver.prefetch(str(src), 4, keeper)[1] is None  # just written: racy, not trusted
    old = time.time_ns() - 2 * HOUR_NS
    os.utime(src, ns=(old, old))
    h, sig = ver.prefetch(str(src), 4, keeper)
    assert sig == (4, os.stat(src).st_mtime_ns)


# ---------------------------------------------------------------------------------------------- crash recovery
def test_interrupted_apply_leaves_partial_and_resume_records_move(web_env, monkeypatch):
    tmp, roots, cfg, con, add = web_env
    for i in range(3):
        d = f"x{i}".encode() * 7
        add("REF", f"r{i}.txt", d)
        add("T1", f"a\\{i}.txt", d)
    pid = make_plan(cfg, con, None, None)
    real = os.rename
    calls = []

    def rename_then_die(a, b, *x, **k):
        real(a, b, *x, **k)
        calls.append(a)
        if len(calls) == 2:
            raise KeyboardInterrupt  # stops after the 2nd move, before it is recorded

    monkeypatch.setattr(os, "rename", rename_then_die)
    with pytest.raises(KeyboardInterrupt):
        apply_plan(cfg, con, pid)
    monkeypatch.setattr(os, "rename", real)
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "partial"
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 1
    apply_plan(cfg, con, pid)  # resume: the unrecorded move is found and recorded, the rest is moved
    acts = _acts(con, pid)
    assert [a["status"] for a in acts] == ["moved"] * 3
    assert sum("earlier run" in (a["message"] or "") for a in acts) == 1
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "applied"
    # an older catalogue may hold a 'draft' plan with moved files: undo still brings them back
    con.execute("UPDATE plans SET status='draft' WHERE id=?", (pid,))
    con.commit()
    undo_plan(cfg, con, pid)
    assert all((roots["t1"] / "a" / f"{i}.txt").exists() for i in range(3))


# ---------------------------------------------------------------------------------------------- aliasing
def test_apply_skips_dup_that_is_the_keeper_through_a_junction(web_env):
    tmp, roots, cfg, con, add = web_env
    (roots["t1"] / "sub").mkdir()
    _winapi.CreateJunction(str(roots["t1"] / "sub"), str(roots["t2"] / "sub"))  # T2\sub is T1\sub
    add("T1", "sub\\a.txt", b"ONLY")
    add("T2", "sub\\a.txt", b"ONLY")  # same physical file
    pid = make_plan(cfg, con, None, None)
    apply_plan(cfg, con, pid)
    a = con.execute("SELECT status, message FROM actions").fetchone()
    assert a["status"] == "skipped" and "same file" in a["message"]
    assert (roots["t1"] / "sub" / "a.txt").read_bytes() == b"ONLY"


def test_apply_refuses_quarantine_paths_as_keeper(web_env):
    tmp, roots, cfg, con, add = web_env
    q, _, _ = add("T1", "_CO_Quarantine\\old\\T1\\a.txt", b"AAAA")  # quarantine folder catalogued by a scan
    d, _, dp = add("T2", "a.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    roles = {r[0]: r[1] for r in con.execute("SELECT file_id, role FROM plan_items WHERE plan_id=?", (pid,))}
    if roles[q] != "keep":
        adjust.keep_file(cfg, con, pid, q)
    apply_plan(cfg, con, pid)
    a = con.execute("SELECT status, message FROM actions").fetchone()
    assert a["status"] == "skipped" and "quarantine folder" in a["message"]
    assert dp.exists()


# ---------------------------------------------------------------------------------------------- web / jobs
def test_production_app_refuses_testserver_host(web_env):
    tmp, roots, cfg, con, add = web_env
    data.clear_caches()
    app = create_app(cfg)
    try:
        assert TestClient(app).get("/jobs").status_code == 400  # Host: testserver
        assert TestClient(app, base_url="http://127.0.0.1:8765").get("/jobs").status_code == 200
    finally:
        app.state.runner.stop()


def test_job_args_validated(web_env):
    tmp, roots, cfg, con, add = web_env
    jobs.validate_args(cfg, "hash", {"kinds": ["document", "other"]})
    with pytest.raises(PlanError, match="kind"):
        jobs.validate_args(cfg, "hash", {"kinds": ["bogus"]})
    for bad in ("..\\..\\x", "a/b", "", 5):
        with pytest.raises(PlanError):
            jobs.validate_args(cfg, "purge", {"plan_id": bad, "confirm": bad})
    data.clear_caches()
    app = create_app(cfg, testing=True)
    c = TestClient(app, follow_redirects=False)
    try:
        import re
        tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/jobs").text).group(1)
        r = c.post("/jobs/start", data={"csrf": tok, "kind": "hash", "kinds": ["bogus"]})
        assert r.status_code == 400
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    finally:
        app.state.runner.stop()


def test_worker_survives_runner_error(web_env, monkeypatch):
    tmp, roots, cfg, con, add = web_env
    real = jobs.log_path
    bad = tmp / "a_directory"
    bad.mkdir()
    monkeypatch.setattr(jobs, "log_path", lambda c, j: bad if j == 1 else real(c, j))  # log cannot be opened
    r = JobRunner(cfg, handlers={"noop": lambda *a: None})
    try:
        j1 = r.submit("noop")
        assert r.wait(j1, 5) == "failed"
        j2 = r.submit("noop")
        assert r.wait(j2, 5) == "done"
    finally:
        r.stop()
