"""Background job runner for the app: one worker thread, FIFO queue, one job at a time.

The worker calls the same engine functions as the CLI, on its own writable connection, and captures what
they print into `data/logs/jobs/<id>.log`. Cancel sets a threading.Event the engine checks between files.
The `jobs` table is written only here (pages read it through read-only connections).
"""
from __future__ import annotations

import io
import json
import queue
import re
import sys
import threading
import time
import traceback
from pathlib import Path

from .apply import PlanError
from .config import Config
from .db import connect

KINDS = ("scan", "hash", "media", "plan", "report", "dry_run", "apply", "undo", "restore", "purge", "adjust",
         "triage", "cull_plan", "file_plan", "file_adjust")
ACTIVE = ("queued", "running")
LOG_CHUNK = 65536


# ---------------------------------------------------------------------------------------------- stdout capture
_routes: dict[int, object] = {}


class _Router(io.TextIOBase):
    """sys.stdout/sys.stderr stand-in: text written by a job's worker thread goes to that job's log."""

    def __init__(self, orig):
        self._orig = orig

    def write(self, s):
        f = _routes.get(threading.get_ident())
        target = f if f is not None else self._orig
        if target is not None:
            target.write(s)
        return len(s)

    def flush(self):
        f = _routes.get(threading.get_ident())
        for t in (f, self._orig):
            if t is not None:
                try:
                    t.flush()
                except (OSError, ValueError):
                    pass

    def isatty(self):
        return False

    def __getattr__(self, name):
        return getattr(self._orig, name)


def _install_router() -> None:
    for name in ("stdout", "stderr"):
        cur = getattr(sys, name)
        if not isinstance(cur, _Router):
            setattr(sys, name, _Router(cur))


# ---------------------------------------------------------------------------------------------- handlers
def _locs(cfg: Config, a: dict):
    names = a.get("locations") or None
    if names:
        cfg.select(names)  # raises on unknown names
    return names


def _h_scan(cfg, con, a, cancel):
    from .scan import run_scan
    run_scan(cfg, con, _locs(cfg, a), cancel=cancel)


def _h_hash(cfg, con, a, cancel):
    from .hashing import run_hash
    run_hash(cfg, con, _locs(cfg, a), a.get("kinds") or None, cancel=cancel)


def _h_media(cfg, con, a, cancel):
    from .media import run_media
    run_media(cfg, con, _locs(cfg, a), cancel=cancel)


def _h_plan(cfg, con, a, cancel):
    from .plan import make_plan
    from .report import write_report
    pid = make_plan(cfg, con, a.get("kinds") or None, a.get("name") or None)
    print(f"report: {write_report(cfg, con, pid)}")
    return f"plan {pid} created"


def _h_report(cfg, con, a, cancel):
    from .report import write_report
    print(write_report(cfg, con, a["plan_id"]))


def _h_dry_run(cfg, con, a, cancel):
    from .apply import apply_plan
    apply_plan(cfg, con, a["plan_id"], dry_run=True, cancel=cancel)


def _h_apply(cfg, con, a, cancel):
    from .apply import apply_plan
    pid = a["plan_id"]
    # Resuming a 'partial' plan would move again files the user restored on purpose: the app refuses that.
    if con.execute("SELECT 1 FROM actions WHERE plan_id=? AND status='restored' LIMIT 1", (pid,)).fetchone():
        raise PlanError(f"refusing: plan {pid} has restored files; build a new plan instead of re-applying it")
    plan = con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()
    if plan is None or plan["status"] not in ("draft", "partial"):
        raise PlanError(f"refusing: plan {pid} cannot be applied (status {plan['status'] if plan else 'missing'})")
    apply_plan(cfg, con, pid, cancel=cancel)


def _h_undo(cfg, con, a, cancel):
    from .apply import undo_plan
    undo_plan(cfg, con, a["plan_id"], cancel=cancel)


def _h_restore(cfg, con, a, cancel):
    from .apply import restore_actions
    r = restore_actions(cfg, con, a["plan_id"], action_ids=a.get("action_ids") or None,
                        folder_prefix=a.get("folders") or None, cancel=cancel)
    return f"{r['restored']} restored, {r['skipped']} skipped, {r['failed']} failed, {r['left']} still quarantined"


def _h_purge(cfg, con, a, cancel):
    from .apply import purge_quarantine
    r = purge_quarantine(cfg, con, a["plan_id"], location=a.get("location") or None, confirm=a.get("confirm"),
                         cancel=cancel)
    freed = sum(r["freed"].values())
    per = ", ".join(f"{v} {b / 1e9:,.2f} GB" for v, b in sorted(r["freed"].items()))
    return (f"{r['purged']} deleted, {r['failed']} kept (failed checks), {freed / 1e9:,.2f} GB freed"
            + (f" ({per})" if per else ""))


def _h_adjust(cfg, con, a, cancel):
    from . import adjust
    op, pid = a.get("op"), a["plan_id"]
    if op == "skip_group":
        oid = adjust.skip_group(cfg, con, pid, a["group_hash"], a.get("note"))
    elif op == "skip_folder":
        oid = adjust.skip_folder(cfg, con, pid, a["location"], a.get("folder", ""), a.get("note"))
    elif op == "keep_file":
        oid = adjust.keep_file(cfg, con, pid, int(a["file_id"]), a.get("note"))
    elif op == "remove":
        adjust.remove_override(cfg, con, pid, int(a["override_id"]))
        return f"adjustment #{a['override_id']} removed"
    else:
        raise PlanError(f"unknown adjust op {op!r}")
    return f"adjustment #{oid} saved ({op})"


def _h_triage(cfg, con, a, cancel):
    from .triage import run_triage
    r = run_triage(cfg, con, _locs(cfg, a), a.get("kinds") or None, limit=a.get("limit"), cancel=cancel)
    return (f"{r['scored']:,} files scored, {r['faces_done']:,} checked for faces, {r['offline']:,} offline"
            + (" (cancelled)" if r["cancelled"] else ""))


def _h_cull_plan(cfg, con, a, cancel):
    from .cull import make_cull_plan
    pid = make_cull_plan(cfg, con, a.get("file_ids") or [], a.get("name") or None,
                         expect_files=a.get("expect_files"), expect_bytes=a.get("expect_bytes"))
    return f"plan {pid} created (cull)"


def _h_file_plan(cfg, con, a, cancel):
    from .filing import make_file_plan
    pid = make_file_plan(cfg, con, _locs(cfg, a), a.get("name") or None, cancel=cancel)
    return f"plan {pid} created (filing)" if pid else "cancelled: no filing plan created"


def _h_file_adjust(cfg, con, a, cancel):
    from .filing import adjust_plan
    return adjust_plan(cfg, con, a["plan_id"], a.get("op") or "", file_ids=a.get("file_ids"), year=a.get("year"),
                       location=a.get("location"), folder=a.get("folder"))


HANDLERS = {"scan": _h_scan, "hash": _h_hash, "media": _h_media, "plan": _h_plan, "report": _h_report,
            "dry_run": _h_dry_run, "apply": _h_apply, "undo": _h_undo, "restore": _h_restore,
            "purge": _h_purge, "adjust": _h_adjust, "triage": _h_triage, "cull_plan": _h_cull_plan,
            "file_plan": _h_file_plan, "file_adjust": _h_file_adjust}

NEEDS_PLAN = {"report", "dry_run", "apply", "undo", "restore", "purge", "adjust", "file_adjust"}
# plan ids are made by plan.make_plan (YYYYMMDD-HHMMSS[-n]); they also name folders under data/plans
PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def config_kinds(cfg: Config) -> set[str]:
    """Kinds the config can produce (what the Jobs page offers)."""
    return set(cfg._ext_kind.values()) | {"sim_result", "other"}


def validate_args(cfg: Config, kind: str, args: dict) -> dict:
    """Light type/shape checks before a job is queued (the engine re-checks everything when it runs)."""
    a = dict(args or {})
    for k in ("locations", "kinds", "folders"):
        if k in a:
            v = a[k] or []
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise PlanError(f"{k} must be a list of strings")
    if a.get("locations"):
        try:
            cfg.select(a["locations"])
        except KeyError as e:
            raise PlanError(str(e)) from None
    if a.get("kinds"):
        bad = sorted(set(a["kinds"]) - config_kinds(cfg))
        if bad:
            raise PlanError(f"unknown kind(s): {', '.join(bad)}")
    if "plan_id" in a and not (isinstance(a["plan_id"], str) and PLAN_ID_RE.match(a["plan_id"])):
        raise PlanError("bad plan id")
    for k in ("file_ids",):
        if k in a:
            try:
                a[k] = [int(x) for x in (a[k] or [])]
            except (TypeError, ValueError):
                raise PlanError(f"{k} must be integers") from None
    for k in ("expect_files", "expect_bytes"):
        if a.get(k) is not None:
            try:
                a[k] = int(a[k])
            except (TypeError, ValueError):
                raise PlanError(f"{k} must be a number") from None
    if a.get("limit") not in (None, ""):
        try:
            a["limit"] = max(0, int(a["limit"]))
        except (TypeError, ValueError):
            raise PlanError("limit must be a number") from None
    else:
        a.pop("limit", None)
    if kind == "triage" and a.get("kinds") and not set(a["kinds"]) <= {"image", "video"}:
        raise PlanError("triage kinds must be image and/or video")
    if a.get("year") not in (None, ""):
        try:
            a["year"] = int(a["year"])
        except (TypeError, ValueError):
            raise PlanError("year must be a number") from None
    else:
        a.pop("year", None)
    if kind == "file_adjust":
        from .filing import ADJUST_OPS
        if a.get("op") not in ADJUST_OPS:
            raise PlanError("unknown filing adjustment")
    if kind == "cull_plan" and not a.get("file_ids"):
        raise PlanError("cull_plan needs file_ids (nothing selected)")
    if "action_ids" in a:
        try:
            a["action_ids"] = [int(x) for x in (a["action_ids"] or [])]
        except (TypeError, ValueError):
            raise PlanError("action_ids must be integers") from None
    if kind in NEEDS_PLAN and not (isinstance(a.get("plan_id"), str) and a["plan_id"]):
        raise PlanError(f"{kind} needs a plan_id")
    return a


# ---------------------------------------------------------------------------------------------- runner
def log_path(cfg: Config, job_id: int) -> Path:
    return Path(cfg.data_dir) / "logs" / "jobs" / f"{int(job_id)}.log"


def read_log(cfg: Config, job_id: int, since: int = 0, max_bytes: int = LOG_CHUNK) -> tuple[str, int]:
    """Text appended to a job's log after byte offset `since` (whole lines only) and the new offset."""
    p = log_path(cfg, job_id)
    try:
        with open(p, "rb") as f:
            f.seek(max(0, int(since)))
            b = f.read(max_bytes)
    except OSError:
        return "", max(0, int(since))
    if len(b) == max_bytes and b"\n" in b:
        b = b[: b.rfind(b"\n") + 1]
    elif b and not b.endswith(b"\n"):
        cut = b.rfind(b"\n")
        b = b[: cut + 1] if cut >= 0 else (b if len(b) == max_bytes else b"")
    return b.decode("utf-8", "replace"), max(0, int(since)) + len(b)


class JobRunner:
    def __init__(self, cfg: Config, on_finish=None, handlers: dict | None = None, autostart: bool = True):
        self.cfg = cfg
        self.on_finish = on_finish
        self.handlers = dict(HANDLERS)
        if handlers:
            self.handlers.update(handlers)
        self.log_dir = Path(cfg.data_dir) / "logs" / "jobs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._q: queue.Queue = queue.Queue()
        self._events: dict[int, threading.Event] = {}
        self._pending: list[int] = []
        self._current: int | None = None
        self._stopping = threading.Event()
        # bookkeeping connection: jobs table only, always used under self._lock
        self._con = connect(cfg.db_path)
        now = time.time()
        self._con.execute("UPDATE jobs SET status='failed', ended=?, summary='failed (server stopped)' "
                          "WHERE status='running'", (now,))
        self._con.execute("UPDATE jobs SET status='cancelled', ended=?, summary='server stopped before it ran' "
                          "WHERE status='queued'", (now,))
        self._con.commit()
        self._thread = threading.Thread(target=self._loop, name="cottage-jobs", daemon=True)
        if autostart:
            self.start()

    # -- public API
    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def submit(self, kind: str, args: dict | None = None) -> int:
        if kind not in self.handlers:
            raise PlanError(f"unknown job kind {kind!r}")
        a = validate_args(self.cfg, kind, args or {}) if kind in KINDS else dict(args or {})
        with self._lock:
            cur = self._con.execute("INSERT INTO jobs(kind, args_json, status) VALUES (?,?,'queued')",
                                    (kind, json.dumps(a)))
            self._con.commit()
            jid = cur.lastrowid
            self._events[jid] = threading.Event()
            self._pending.append(jid)
        self._q.put(jid)
        return jid

    def cancel(self, job_id: int) -> bool:
        with self._lock:
            ev = self._events.get(job_id)
            if ev is None:
                return False
            ev.set()
            if job_id in self._pending:
                self._pending.remove(job_id)
                self._con.execute("UPDATE jobs SET status='cancelled', ended=?, summary='cancelled before it ran' "
                                  "WHERE id=? AND status='queued'", (time.time(), job_id))
                self._con.commit()
                self._cond.notify_all()
            return True

    def busy(self) -> bool:
        with self._lock:
            return self._current is not None or bool(self._pending)

    def current(self) -> int | None:
        with self._lock:
            return self._current

    def active_ids(self) -> list[int]:
        with self._lock:
            return ([self._current] if self._current is not None else []) + list(self._pending)

    def status(self, job_id: int) -> str | None:
        with self._lock:
            r = self._con.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            return r["status"] if r else None

    def wait(self, job_id: int, timeout: float | None = None) -> str | None:
        """Block until the job has finished (or timeout); returns its status."""
        end = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                r = self._con.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
                if r is None or r["status"] not in ACTIVE:
                    return r["status"] if r else None
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    return r["status"]
                self._cond.wait(timeout=left if left is not None else 1.0)

    def stop(self, timeout: float = 10.0) -> None:
        self._stopping.set()
        with self._lock:
            for ev in self._events.values():
                ev.set()
        self._q.put(None)
        if self._thread.is_alive():
            self._thread.join(timeout)
        with self._lock:
            try:
                self._con.close()
            except Exception:  # noqa: BLE001
                pass

    # -- worker
    def _loop(self) -> None:
        while not self._stopping.is_set():
            jid = self._q.get()
            if jid is None:
                break
            with self._lock:
                if jid not in self._pending:  # cancelled while queued
                    self._events.pop(jid, None)
                    continue
                self._pending.remove(jid)
                self._current = jid
            try:
                self._run(jid)
            except BaseException as e:  # noqa: BLE001 - e.g. log file or bookkeeping write failed: keep the worker alive
                print(f"job {jid}: runner error: {type(e).__name__}: {e}", file=sys.__stderr__)
                with self._lock:
                    try:
                        self._con.execute("UPDATE jobs SET status='failed', ended=?, summary=? WHERE id=? AND "
                                          "status IN ('queued','running')",
                                          (time.time(), f"runner error: {type(e).__name__}: {e}"[:1000], jid))
                        self._con.commit()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                with self._lock:
                    self._current = None
                    self._events.pop(jid, None)
                    self._cond.notify_all()

    def _run(self, jid: int) -> None:
        with self._lock:
            row = self._con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            ev = self._events[jid]
        kind, args = row["kind"], json.loads(row["args_json"] or "{}")
        lp = log_path(self.cfg, jid)
        with self._lock:
            self._con.execute("UPDATE jobs SET status='running', started=?, log_path=? WHERE id=?",
                              (time.time(), str(lp), jid))
            self._con.commit()
        status, summary = "done", ""
        f = open(lp, "a", encoding="utf-8", buffering=1)
        _install_router()
        _routes[threading.get_ident()] = f
        try:
            print(f"job {jid}: {kind} {json.dumps(args)}  started {time.strftime('%Y-%m-%d %H:%M:%S')}")
            con = connect(self.cfg.db_path)
            try:
                res = self.handlers[kind](self.cfg, con, args, ev)
            finally:
                con.close()
            if ev.is_set():
                status = "cancelled"
            summary = res if isinstance(res, str) and res else ""
        except PlanError as e:
            status, summary = "failed", str(e)
            print(f"refused: {e}")
        except BaseException as e:  # noqa: BLE001 - a job must never kill the worker
            status, summary = "failed", f"{type(e).__name__}: {e}"
            traceback.print_exc(file=f)
        finally:
            print(f"job {jid}: {status}  {time.strftime('%Y-%m-%d %H:%M:%S')}" + (f"  {summary}" if summary else ""))
            _routes.pop(threading.get_ident(), None)
            f.close()
        if not summary:
            summary = _tail_line_before_footer(lp)
        with self._lock:
            self._con.execute("UPDATE jobs SET status=?, ended=?, summary=? WHERE id=?",
                              (status, time.time(), summary[:1000], jid))
            self._con.commit()
        if self.on_finish is not None:
            try:
                self.on_finish({"id": jid, "kind": kind, "args": args, "status": status, "summary": summary})
            except Exception as e:  # noqa: BLE001
                print(f"job {jid}: on_finish failed: {e}", file=sys.__stderr__)


def _tail_line_before_footer(p: Path) -> str:
    """Last engine line of a log (skipping the runner's own 'job N: status' footer)."""
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - 8192))
            lines = [x.strip() for x in f.read().decode("utf-8", "replace").splitlines() if x.strip()]
    except OSError:
        return ""
    lines = [x for x in lines if not x.startswith("job ")]
    return lines[-1][:500] if lines else ""
