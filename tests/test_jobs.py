"""Job runner: FIFO, one at a time, failures captured, cancel, stale jobs on start. Temp catalogue only."""
import threading
import time

import pytest

from cottage import jobs
from cottage.apply import PlanError
from cottage.plan import make_plan


@pytest.fixture
def runner_env(web_env):
    tmp, roots, cfg, con, add = web_env
    trace = []
    lock = threading.Lock()
    gate = threading.Event()

    def rec(cfg_, con_, a, cancel):
        with lock:
            trace.append(("start", a["n"]))
        if a.get("block"):
            gate.wait(10)
        print(f"hello from {a['n']}")
        time.sleep(0.02)
        with lock:
            trace.append(("end", a["n"]))
        return f"did {a['n']}"

    def boom(cfg_, con_, a, cancel):
        print("about to fail")
        raise RuntimeError("kaput")

    def slow(cfg_, con_, a, cancel):
        for i in range(500):
            if cancel.is_set():
                print(f"stopped at {i}")
                return
            time.sleep(0.01)

    finished = []
    r = jobs.JobRunner(cfg, on_finish=finished.append, handlers={"rec": rec, "boom": boom, "slow": slow})
    yield tmp, roots, cfg, con, add, r, trace, gate, finished
    r.stop()


def test_fifo_one_at_a_time_and_logs(runner_env):
    tmp, roots, cfg, con, add, r, trace, gate, finished = runner_env
    ids = [r.submit("rec", {"n": i, "block": i == 0}) for i in range(4)]
    time.sleep(0.2)
    assert r.busy() and r.current() == ids[0] and r.active_ids() == ids
    assert trace == [("start", 0)]  # the others wait their turn
    gate.set()
    for j in ids:
        assert r.wait(j, 10) == "done"
    assert trace == [x for i in range(4) for x in (("start", i), ("end", i))]
    assert not r.busy()
    row = con.execute("SELECT * FROM jobs WHERE id=?", (ids[2],)).fetchone()
    assert row["summary"] == "did 2" and row["started"] and row["ended"]
    text, off = jobs.read_log(cfg, ids[2])
    assert "hello from 2" in text and off > 0
    assert jobs.read_log(cfg, ids[2], off) == ("", off)
    assert [f["id"] for f in finished] == ids


def test_failure_captured(runner_env):
    tmp, roots, cfg, con, add, r, trace, gate, finished = runner_env
    j = r.submit("boom")
    assert r.wait(j, 10) == "failed"
    row = con.execute("SELECT * FROM jobs WHERE id=?", (j,)).fetchone()
    assert "kaput" in row["summary"]
    text, _ = jobs.read_log(cfg, j)
    assert "about to fail" in text and "Traceback" in text
    j2 = r.submit("rec", {"n": 9})  # the worker survives
    assert r.wait(j2, 10) == "done"


def test_refusal_is_failed_job(runner_env):
    tmp, roots, cfg, con, add, r, trace, gate, finished = runner_env
    j = r.submit("purge", {"plan_id": "nope", "confirm": "nope"})
    assert r.wait(j, 10) == "failed"
    assert "no such plan" in con.execute("SELECT summary FROM jobs WHERE id=?", (j,)).fetchone()[0]
    with pytest.raises(PlanError):
        r.submit("teleport")
    with pytest.raises(PlanError):
        r.submit("scan", {"locations": ["NOPE"]})
    with pytest.raises(PlanError):
        r.submit("apply", {})


def test_cancel_running_and_queued(runner_env):
    tmp, roots, cfg, con, add, r, trace, gate, finished = runner_env
    a = r.submit("slow")
    b = r.submit("rec", {"n": 1})
    time.sleep(0.15)
    assert r.cancel(b)  # queued: never runs
    assert r.status(b) == "cancelled"
    assert r.cancel(a)
    assert r.wait(a, 10) == "cancelled"
    assert "stopped at" in jobs.read_log(cfg, a)[0]
    time.sleep(0.1)
    assert ("start", 1) not in trace
    assert not r.cancel(a)  # already finished


def test_stale_jobs_marked_on_start(runner_env):
    tmp, roots, cfg, con, add, r, trace, gate, finished = runner_env
    r.stop()
    con.execute("INSERT INTO jobs(kind, args_json, status, started) VALUES ('scan', '{}', 'running', 1)")
    con.execute("INSERT INTO jobs(kind, args_json, status) VALUES ('apply', '{}', 'queued')")
    con.commit()
    r2 = jobs.JobRunner(cfg, handlers={})
    try:
        rows = {x["kind"]: x for x in con.execute("SELECT * FROM jobs")}
        assert rows["scan"]["status"] == "failed" and "server stopped" in rows["scan"]["summary"]
        assert rows["apply"]["status"] == "cancelled"  # never auto-run an old destructive job
    finally:
        r2.stop()


def test_engine_jobs_end_to_end(runner_env):
    tmp, roots, cfg, con, add, r, trace, gate, finished = runner_env
    add("REF", "a.txt", b"AAAA")
    add("T1", "a.txt", b"AAAA")
    pid = make_plan(cfg, con, None, None)
    j = r.submit("dry_run", {"plan_id": pid})
    assert r.wait(j, 10) == "done"
    assert "1 would move" in con.execute("SELECT summary FROM jobs WHERE id=?", (j,)).fetchone()[0]
    assert r.wait(r.submit("apply", {"plan_id": pid}), 10) == "done"
    assert not (roots["t1"] / "a.txt").exists()
    aid = con.execute("SELECT id FROM actions").fetchone()[0]
    assert r.wait(r.submit("restore", {"plan_id": pid, "action_ids": [aid]}), 10) == "done"
    assert (roots["t1"] / "a.txt").exists()
    # the app refuses to re-apply a plan with restored files (it would move them again)
    con.execute("UPDATE plans SET status='partial' WHERE id=?", (pid,))
    con.commit()
    j = r.submit("apply", {"plan_id": pid})
    assert r.wait(j, 10) == "failed"
    assert (roots["t1"] / "a.txt").exists()
