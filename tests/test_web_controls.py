"""Phase B web controls: POST security, GET never mutates, end-to-end dry run / adjust / apply / restore / purge.
Temp catalogue and temp folders only."""
import re
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from cottage.jobs import JobRunner
from cottage.plan import make_plan
from cottage.web import data
from cottage.web.app import create_app

ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def site(web_env):
    tmp, roots, cfg, con, add = web_env
    data.clear_caches()
    cfg.quarantine_days = 0
    ids = {}
    for i in range(4):
        d = f"doc-{i}".encode() * 50
        add("REF", f"keep\\{i}.txt", d)
        ids[i] = add("T1", f"Old\\Sub{i % 2}\\{i}.txt", d)[0]
    pid = make_plan(cfg, con, None, "web")
    app = create_app(cfg, testing=True)
    c = TestClient(app, follow_redirects=False)
    yield tmp, roots, cfg, con, pid, app, c, ids
    app.state.runner.stop()


def token(c, url="/jobs"):
    m = re.search(r'name="csrf" value="([^"]+)"', c.get(url).text)
    assert m, "CSRF token missing from page"
    return m.group(1)


def job_id(resp):
    assert resp.status_code == 303, (resp.status_code, resp.text)
    m = re.match(r"/jobs/(\d+)$", resp.headers["location"])
    assert m, resp.headers["location"]
    return int(m.group(1))


def finish(app, c, jid):
    assert app.state.runner.wait(jid, 20) in ("done", "failed", "cancelled")
    text, off = "", 0
    while True:
        d = c.get(f"/jobs/{jid}/log", params={"since": off}).json()
        text += d["text"]
        off = d["offset"]
        if not d["text"]:
            return d, text


def snapshot(path):
    c = sqlite3.connect(path)
    tabs = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    out = {t: c.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tabs}
    c.close()
    return out


# ---------------------------------------------------------------------------------------------- security
def test_post_requires_csrf_and_same_origin(site):
    tmp, roots, cfg, con, pid, app, c, ids = site
    tok = token(c)
    url = f"/plans/{pid}/dry-run"
    assert c.post(url).status_code == 403
    assert c.post(url, data={"csrf": "wrong"}).status_code == 403
    assert c.post(url, data={"csrf": tok}, headers={"origin": "http://evil.example"}).status_code == 403
    assert c.post(url, data={"csrf": tok}, headers={"origin": "null"}).status_code == 403
    assert c.post(url, data={"csrf": tok}, headers={"origin": "http://127.0.0.1:9999"}).status_code == 403
    assert c.post(url, data={"csrf": tok}, headers={"host": "evil.example"}).status_code == 400
    assert c.post("/jobs/start", content=b'{"kind":"scan"}', headers={"content-type": "application/json",
                                                                       "x-csrf-token": tok}).status_code == 415
    for u in ("/jobs/start", f"/plans/{pid}/apply", f"/plans/{pid}/adjust", f"/quarantine/{pid}/restore",
              f"/quarantine/{pid}/undo", f"/quarantine/{pid}/purge", "/jobs/1/cancel"):
        assert c.post(u, data={"kind": "scan"}).status_code == 403, u
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    # with token + allowed origin (or no origin) it works; the header form works too
    jid = job_id(c.post(url, data={"csrf": tok}, headers={"origin": ORIGIN}))
    finish(app, c, jid)
    jid = job_id(c.post(url, headers={"x-csrf-token": tok, "origin": "http://localhost:8765"}))
    finish(app, c, jid)
    # a new server start means a new token
    app2 = create_app(cfg, testing=True)
    try:
        assert app2.state.csrf != tok
        assert TestClient(app2).post(url, data={"csrf": tok}).status_code == 403
    finally:
        app2.state.runner.stop()


def test_get_routes_never_mutate(site):
    tmp, roots, cfg, con, pid, app, c, ids = site
    tok = token(c)
    jid = job_id(c.post(f"/plans/{pid}/dry-run", data={"csrf": tok}))
    finish(app, c, jid)
    before = snapshot(cfg.db_path)
    for u in ("/", "/plans", f"/plans/{pid}", f"/plans/{pid}/folders", "/quarantine", f"/quarantine/{pid}",
              "/jobs", f"/jobs/{jid}", f"/jobs/{jid}/log", f"/jobs/{jid}/log?since=5",
              f"/plans/{pid}/adjust", f"/plans/{pid}/apply", f"/quarantine/{pid}/purge?confirm={pid}"):
        r = c.get(u)
        assert r.status_code in (200, 405), (u, r.status_code)
    assert snapshot(cfg.db_path) == before


# ---------------------------------------------------------------------------------------------- end to end
def test_dry_run_adjust_apply_restore_purge(site):
    tmp, roots, cfg, con, pid, app, c, ids = site
    tok = token(c, f"/plans/{pid}")
    page = c.get(f"/plans/{pid}").text
    assert "Apply&hellip;" in page and "Skip group" in page and "Keep this copy" in page
    assert "Files are moved to _CO_Quarantine on the same drive, nothing is deleted" in page

    d, log = finish(app, c, job_id(c.post(f"/plans/{pid}/dry-run", data={"csrf": tok})))
    assert d["status"] == "done" and "4 would move" in log and "4 would move" in d["summary"]
    assert con.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0

    # adjust: skip a folder (from a card), then remove it again; the cached plan page follows
    r = c.post(f"/plans/{pid}/adjust", data={"csrf": tok, "op": "skip_folder", "location": "T1",
                                              "folder": "Old\\Sub1", "back": f"/plans/{pid}?page=1"})
    assert r.status_code == 303 and r.headers["location"] == f"/plans/{pid}?page=1"
    page = c.get(f"/plans/{pid}").text
    assert page.count("badge grey\">skipped (adjusted)") == 2 and "skip folder T1\\Old\\Sub1" in page
    oid = con.execute("SELECT id FROM plan_overrides").fetchone()[0]
    assert c.post(f"/plans/{pid}/adjust", data={"csrf": tok, "op": "remove", "override_id": oid,
                                                 "back": "https://evil.example/"}).headers["location"] == f"/plans/{pid}"
    assert "badge grey\">skipped (adjusted)" not in c.get(f"/plans/{pid}").text
    r = c.post(f"/plans/{pid}/adjust", data={"csrf": tok, "op": "keep_file", "file_id": 999999})
    assert r.status_code == 409 and "not in plan" in r.text
    h = con.execute("SELECT group_hash FROM plan_items WHERE file_id=?", (ids[3],)).fetchone()[0]
    assert c.post(f"/plans/{pid}/adjust", data={"csrf": tok, "op": "skip_group", "group_hash": h}).status_code == 303

    d, log = finish(app, c, job_id(c.post(f"/plans/{pid}/apply", data={"csrf": tok})))
    assert d["status"] == "done", log
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 3
    assert (roots["t1"] / "Old" / "Sub1" / "3.txt").exists()  # skipped group stayed
    page = c.get(f"/plans/{pid}").text
    assert "quarantined" in page and "Skip group" not in page and "Apply&hellip;" not in page
    assert c.post(f"/plans/{pid}/adjust", data={"csrf": tok, "op": "skip_group", "group_hash": h}).status_code == 409
    assert c.post(f"/plans/{pid}/apply", data={"csrf": tok}).status_code == 409  # applied

    # restore selected: one file by id + one folder
    q = c.get(f"/quarantine/{pid}", params={"d": str(roots["t1"]) + "\\Old\\Sub0"}).text
    assert "Restore selected" in q and 'name="ids"' in q
    a0 = con.execute("SELECT id FROM actions WHERE file_id=?", (ids[0],)).fetchone()[0]
    d, log = finish(app, c, job_id(c.post(f"/quarantine/{pid}/restore", data={"csrf": tok, "ids": [a0]})))
    assert d["status"] == "done" and (roots["t1"] / "Old" / "Sub0" / "0.txt").exists()
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "partial"
    assert c.post(f"/plans/{pid}/apply", data={"csrf": tok}).status_code == 409  # has restored files

    # Empty quarantine: wrong confirm refused, right confirm deletes the remaining quarantined copies
    q = c.get(f"/quarantine/{pid}").text
    assert "Empty quarantine" in q and 'data-must="%s"' % pid in q
    assert c.post(f"/quarantine/{pid}/purge", data={"csrf": tok, "location": "T1", "confirm": "x"}).status_code == 400
    d, log = finish(app, c, job_id(c.post(f"/quarantine/{pid}/purge",
                                          data={"csrf": tok, "location": "T1", "confirm": pid})))
    assert d["status"] == "done" and "2 deleted" in d["summary"] and "freed" in d["summary"]
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='purged'").fetchone()[0] == 2
    assert not (tmp / "vol" / "_CO_Quarantine").exists()
    assert all((roots["ref"] / "keep" / f"{i}.txt").exists() for i in range(4))
    assert (tmp / "data" / "plans" / pid / "purge.csv").exists()
    assert "Nothing is in quarantine" in c.get(f"/quarantine/{pid}").text


def test_purge_waits_for_quarantine_days(site):
    tmp, roots, cfg, con, pid, app, c, ids = site
    tok = token(c)
    finish(app, c, job_id(c.post(f"/plans/{pid}/apply", data={"csrf": tok})))
    cfg.quarantine_days = 7
    q = c.get(f"/quarantine/{pid}").text
    assert "available on" in q and "Delete permanently" not in q
    assert c.post(f"/quarantine/{pid}/purge", data={"csrf": tok, "location": "T1", "confirm": pid}).status_code == 409
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 4
    # undo restores everything
    d, _ = finish(app, c, job_id(c.post(f"/quarantine/{pid}/undo", data={"csrf": tok})))
    assert d["status"] == "done"
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "undone"


def test_destructive_posts_refused_while_busy_and_cancel(web_env):
    tmp, roots, cfg, con, add = web_env
    data.clear_caches()
    add("REF", "a.txt", b"AAAA")
    add("T1", "a.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    gate = threading.Event()

    def hold(cfg_, con_, a, cancel):
        while not (gate.is_set() or cancel.is_set()):
            cancel.wait(0.02)

    runner = JobRunner(cfg, handlers={"hold": hold})
    app = create_app(cfg, runner=runner, testing=True)
    c = TestClient(app, follow_redirects=False)
    try:
        tok = token(c)
        jid = runner.submit("hold")
        assert "disabled while a job runs" in c.get(f"/plans/{pid}").text
        assert c.post(f"/plans/{pid}/apply", data={"csrf": tok}).status_code == 409
        assert c.post(f"/quarantine/{pid}/undo", data={"csrf": tok}).status_code == 409
        # scans may queue behind it
        sid = job_id(c.post("/jobs/start", data={"csrf": tok, "kind": "scan", "locations": ["T1"]}))
        assert c.get(f"/jobs/{sid}").status_code == 200
        r = c.post(f"/jobs/{sid}/cancel", data={"csrf": tok})
        assert r.status_code == 303 and runner.status(sid) == "cancelled"
        c.post(f"/jobs/{jid}/cancel", data={"csrf": tok})
        assert runner.wait(jid, 10) == "cancelled"
        assert c.post("/jobs/start", data={"csrf": tok, "kind": "apply"}).status_code == 400
        assert c.post("/jobs/start", data={"csrf": tok, "kind": "scan", "locations": ["NOPE"]}).status_code == 400
        assert (roots["t1"] / "a.txt").exists()
    finally:
        gate.set()
        runner.stop()
