"""Read-only data access for the viewer. No INSERT/UPDATE/DELETE anywhere in this package."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

from ..config import Config
from ..report import folder_stats


def open_ro(db_path: str) -> sqlite3.Connection:
    """Read-only connection (rule 1): writes raise sqlite3.OperationalError."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


# ---------------------------------------------------------------- formatting
def fmt_dt(ts) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (OSError, ValueError, OverflowError):
        return ""


def fmt_size(n) -> str:
    n = int(n or 0)
    if n >= 1e9:
        return f"{n / 1e9:.2f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.1f} MB"
    if n >= 1e3:
        return f"{n / 1e3:.0f} KB"
    return f"{n} B"


def fmt_dur(s) -> str:
    if not s:
        return ""
    s = int(round(float(s)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------- dashboard
_loc_cache: dict = {"t": 0.0, "v": None, "gen": 0}
_loc_lock = threading.Lock()
LOC_TTL = 120


def location_stats(cfg: Config, con: sqlite3.Connection) -> list[dict]:
    with _loc_lock:
        if _loc_cache["v"] is not None and time.time() - _loc_cache["t"] < LOC_TTL:
            return _loc_cache["v"]
        gen = _loc_cache["gen"]
    out = []
    for loc in cfg.locations.values():
        n, b = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE location=? AND missing=0",
                           (loc.name,)).fetchone()
        s = con.execute("SELECT finished, status FROM scans WHERE location=? ORDER BY id DESC LIMIT 1",
                        (loc.name,)).fetchone()
        e = con.execute("SELECT COUNT(*) FROM errors WHERE location=?", (loc.name,)).fetchone()[0]
        out.append({"name": loc.name, "role": loc.role, "root": loc.root, "files": n, "bytes": b,
                    "scan_time": fmt_dt(s["finished"]) if s else "never", "scan_status": s["status"] if s else "",
                    "errors": e})
    with _loc_lock:
        if _loc_cache["gen"] == gen:  # not invalidated by a finished job while we were counting
            _loc_cache.update(t=time.time(), v=out)
    return out


def plans_list(con: sqlite3.Connection) -> list[dict]:
    out = []
    kinds = plan_kinds(con)
    for r in con.execute("SELECT id, created, scope_json, status FROM plans ORDER BY created DESC"):
        try:
            sc = json.loads(r["scope_json"] or "{}")
        except ValueError:
            sc = {}
        counts = sc.get("counts") or {}
        kind = kinds.get(r["id"], "dedup")
        out.append({"id": r["id"], "name": sc.get("name") or "", "status": r["status"], "kind": kind,
                    "created": fmt_dt(r["created"]), "groups": sc.get("groups", 0),
                    "dup_files": (counts.get("file", 0) + counts.get("dup_of_filed", 0)) if kind == "file"
                    else counts.get("cull" if kind == "cull" else "dup", 0),
                    "reclaim": sc.get("reclaimable_bytes", 0)})
    return out


def plan_kinds(con: sqlite3.Connection) -> dict[str, str]:
    if not _has_table(con, "plan_kind"):
        return {}
    return {r[0]: r[1] for r in con.execute("SELECT plan_id, kind FROM plan_kind")}


def quarantine_summary(con: sqlite3.Connection, plan_id: str | None = None) -> list[dict]:
    """Per plan x target volume: files still quarantined (status='moved')."""
    where, args = "a.status='moved'", []
    if plan_id:
        where += " AND a.plan_id=?"
        args.append(plan_id)
    drive = ("CASE WHEN instr(a.dst, '\\_CO_Quarantine\\')>0 "
             "THEN substr(a.dst, 1, instr(a.dst, '\\_CO_Quarantine\\')-1) ELSE substr(a.dst,1,3) END")
    q = (f"SELECT a.plan_id, {drive} AS vol, COUNT(*) n, COALESCE(SUM(f.size),0) b, MIN(a.at) t0, MAX(a.at) t1 "
         f"FROM actions a LEFT JOIN files f ON f.id=a.file_id WHERE {where} GROUP BY a.plan_id, vol "
         f"ORDER BY a.plan_id DESC, vol")
    now = time.time()
    return [{"plan_id": r["plan_id"], "vol": r["vol"], "files": r["n"], "bytes": r["b"],
             "age_days": int((now - r["t0"]) // 86400) if r["t0"] else 0} for r in con.execute(q, args)]


# ---------------------------------------------------------------- plan cache (cleared when a job finishes)
class PlanData:
    def __init__(self, cfg: Config, con: sqlite3.Connection, plan_id: str):
        self.plan_id = plan_id
        rows = con.execute(
            "SELECT p.group_hash, p.role, p.reason, p.file_id, f.location, f.relpath, f.size, f.kind, f.name, "
            "f.mtime_ns FROM plan_items p JOIN files f ON f.id=p.file_id WHERE p.plan_id=?", (plan_id,)).fetchall()
        groups: dict[str, dict] = {}
        self.by_loc: dict[str, list[int]] = {}
        self.by_kind: dict[str, list[int]] = {}
        self.cnt: dict[str, list[int]] = {}
        for r in rows:
            loc = cfg.locations.get(r["location"])
            full = loc.full_path(r["relpath"]) if loc else f"{r['location']}:{r['relpath']}"
            rel = r["relpath"]
            it = {"file_id": r["file_id"], "role": r["role"], "reason": r["reason"], "location": r["location"],
                  "folder": rel.rsplit("\\", 1)[0] if "\\" in rel else "", "path": full, "size": r["size"], "kind": r["kind"], "name": r["name"], "mtime_ns": r["mtime_ns"]}
            g = groups.get(r["group_hash"])
            if g is None:
                g = groups[r["group_hash"]] = {"hash": r["group_hash"], "members": [], "rec": 0, "size": r["size"],
                                               "kind": r["kind"], "locs": set(), "roles": set(), "keeper": ""}
            g["members"].append(it)
            g["locs"].add(r["location"])
            g["roles"].add(r["role"])
            c = self.cnt.setdefault(r["role"], [0, 0])
            c[0] += 1
            c[1] += r["size"]
            if r["role"] in ("dup", "cull", "file", "dup_of_filed"):
                g["rec"] += r["size"]
                for d, k in ((self.by_loc, r["location"]), (self.by_kind, r["kind"])):
                    a = d.setdefault(k, [0, 0])
                    a[0] += 1
                    a[1] += r["size"]
            if r["role"] == "keep":
                g["keeper"] = full
        for g in groups.values():
            g["members"].sort(key=lambda i: (i["role"] != "keep", i["location"], i["path"].lower()))
            g["haystack"] = "\n".join(i["path"].lower() for i in g["members"])
            if not g["keeper"]:
                g["keeper"] = g["members"][0]["path"]
        self.groups = groups
        self.n_groups = len(groups)
        self._sorted = {
            "reclaim": sorted(groups.values(), key=lambda g: (-g["rec"], g["hash"])),
            "size": sorted(groups.values(), key=lambda g: (-g["size"], g["hash"])),
            "path": sorted(groups.values(), key=lambda g: (g["keeper"].lower(), g["hash"])),
        }
        self.locations = sorted({i["location"] for g in groups.values() for i in g["members"]})
        self.kinds = sorted({g["kind"] for g in groups.values()})
        self._folders = None
        self._folder_lock = threading.Lock()

    def filtered(self, loc="", kind="", text="", min_mb=0.0, role="", sort="reclaim") -> list[dict]:
        text = text.strip().lower()
        out = []
        for g in self._sorted.get(sort, self._sorted["reclaim"]):
            if loc and loc not in g["locs"]:
                continue
            if kind and g["kind"] != kind:
                continue
            if role and role != "all" and role not in g["roles"]:
                continue
            if min_mb and g["size"] < min_mb * 1e6:
                continue
            if text and text not in g["haystack"]:
                continue
            out.append(g)
        return out

    def folders(self, cfg: Config, con: sqlite3.Connection):
        with self._folder_lock:
            if self._folders is None:
                self._folders = folder_stats(cfg, con, self.plan_id)
            return self._folders


_plans: dict[str, PlanData] = {}
_plans_lock = threading.Lock()


def get_plan_data(cfg: Config, con: sqlite3.Connection, plan_id: str) -> PlanData:
    with _plans_lock:
        pd = _plans.get(plan_id)
        if pd is None:
            pd = _plans[plan_id] = PlanData(cfg, con, plan_id)
        return pd


def clear_caches() -> None:
    """Called when a job finishes: plan_items, actions and files may have changed."""
    with _plans_lock:
        _plans.clear()
    with _loc_lock:
        _loc_cache.update(t=0.0, v=None, gen=_loc_cache["gen"] + 1)
    clear_triage_cache()


# ---------------------------------------------------------------- per-page lookups (never cached)
def item_extras(con: sqlite3.Connection, plan_id: str, file_ids: list[int]) -> tuple[dict, dict]:
    """(media rows by file_id, {file_id: quarantine dst}) for the given files."""
    if not file_ids:
        return {}, {}
    ph = ",".join("?" * len(file_ids))
    media = {r["file_id"]: dict(r) for r in con.execute(
        f"SELECT file_id, capture_dt, date_source, width, height, duration_s FROM media WHERE file_id IN ({ph})",
        file_ids)}
    moved = {r["file_id"]: r["dst"] for r in con.execute(
        f"SELECT file_id, dst FROM actions WHERE plan_id=? AND status='moved' AND file_id IN ({ph})",
        [plan_id] + file_ids)}
    return media, moved


# ---------------------------------------------------------------- quarantine folder browser
_SRC_RE = re.compile(r"^(\\\\[^\\]+\\[^\\]+|[A-Za-z]:)(.*)$")


def split_src(src: str) -> tuple[list[str], str]:
    """Original path -> (folder tokens incl. root token, file name)."""
    m = _SRC_RE.match(src)
    if m:
        root, rest = m.group(1), m.group(2)
    else:
        root, rest = "", src
    parts = [p for p in rest.split("\\") if p != ""]
    name = parts[-1] if parts else ""
    return ([root] if root else []) + parts[:-1], name


def quarantine_listing(con: sqlite3.Connection, plan_id: str, folder: str) -> dict:
    """Entries below `folder` (a string compared against DB paths only; never touches the file system)."""
    sub: dict[str, list[int]] = {}
    files: list[dict] = []
    flow = folder.lower()
    for r in con.execute(
            "SELECT a.id, a.file_id, a.src, a.dst, a.full_hash, f.size, f.kind, f.name FROM actions a "
            "LEFT JOIN files f ON f.id=a.file_id WHERE a.plan_id=? AND a.status='moved' ORDER BY a.src", (plan_id,)):
        toks, name = split_src(r["src"])
        key = "\\".join(toks)
        low = key.lower()
        if low == flow:
            files.append({"action_id": r["id"], "file_id": r["file_id"], "src": r["src"], "dst": r["dst"],
                          "hash": r["full_hash"], "size": r["size"] or 0, "kind": r["kind"] or "", "name": name})
        elif (not flow) or low.startswith(flow + "\\"):
            depth = len(toks_of(folder))
            full = "\\".join(toks[:depth + 1])
            a = sub.setdefault(full, [0, 0])
            a[0] += 1
            a[1] += r["size"] or 0
    return {"folders": [{"path": k, "name": k.rsplit("\\", 1)[-1], "files": v[0], "bytes": v[1]}
                        for k, v in sorted(sub.items(), key=lambda kv: kv[0].lower())],
            "files": files}


def toks_of(folder: str) -> list[str]:
    if not folder:
        return []
    m = _SRC_RE.match(folder)
    if m:
        root, rest = m.group(1), m.group(2)
        return [root] + [p for p in rest.split("\\") if p]
    return [p for p in folder.split("\\") if p]


def breadcrumbs(folder: str) -> list[dict]:
    toks = toks_of(folder)
    return [{"name": t, "path": "\\".join(toks[:i + 1])} for i, t in enumerate(toks)]


def keeper_paths(cfg: Config, con: sqlite3.Connection, plan_id: str, file_ids: list[int]) -> dict[int, str]:
    if not file_ids:
        return {}
    ph = ",".join("?" * len(file_ids))
    out = {}
    for r in con.execute(
            "SELECT pi.file_id, k.location, k.relpath FROM plan_items pi "
            "JOIN plan_items pk ON pk.plan_id=pi.plan_id AND pk.group_hash=pi.group_hash AND pk.role='keep' "
            f"JOIN files k ON k.id=pk.file_id WHERE pi.plan_id=? AND pi.file_id IN ({ph})", [plan_id] + file_ids):
        loc = cfg.locations.get(r["location"])
        out[r["file_id"]] = loc.full_path(r["relpath"]) if loc else r["relpath"]
    return out


# ---------------------------------------------------------------- Phase B: jobs, adjustments, quarantine controls
JOB_ACTIVE = ("queued", "running")


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _job(r) -> dict:
    try:
        args = json.loads(r["args_json"] or "{}")
    except ValueError:
        args = {}
    started, ended = r["started"], r["ended"]
    dur = ""
    if started:
        secs = int((ended or time.time()) - started)
        dur = f"{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}"
    brief = {k: v for k, v in args.items() if k not in ("confirm",) and v not in (None, "", [])}
    return {"id": r["id"], "kind": r["kind"], "args": args, "brief": ", ".join(
        f"{k}={','.join(map(str, v)) if isinstance(v, list) else v}" for k, v in brief.items())[:200],
            "status": r["status"], "started": fmt_dt(started), "ended": fmt_dt(ended), "duration": dur,
            "summary": r["summary"] or "", "active": r["status"] in JOB_ACTIVE}


def jobs_list(con: sqlite3.Connection, limit: int = 50) -> list[dict]:
    if not _has_table(con, "jobs"):
        return []
    return [_job(r) for r in con.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]


def job_get(con: sqlite3.Connection, job_id: int) -> dict | None:
    if not _has_table(con, "jobs"):
        return None
    r = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return _job(r) if r else None


def active_jobs(con: sqlite3.Connection) -> list[dict]:
    if not _has_table(con, "jobs"):
        return []
    return [_job(r) for r in con.execute("SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY id")]


def plan_overrides(con: sqlite3.Connection, plan_id: str) -> list[dict]:
    if not _has_table(con, "plan_overrides"):
        return []
    from ..adjust import describe
    return [dict(r, text=describe(dict(r)), created_s=fmt_dt(r["created"])) for r in con.execute(
        "SELECT * FROM plan_overrides WHERE plan_id=? ORDER BY id", (plan_id,))]


def plan_action_counts(con: sqlite3.Connection, plan_id: str) -> dict[str, int]:
    return {r[0]: r[1] for r in con.execute(
        "SELECT status, COUNT(*) FROM actions WHERE plan_id=? GROUP BY status", (plan_id,))}


def quarantine_locations(cfg: Config, con: sqlite3.Connection, plan_id: str) -> list[dict]:
    """Per source location (= one drive): files still quarantined, size, and when Empty becomes available."""
    days = cfg.quarantine_days
    now = time.time()
    out = []
    for r in con.execute(
            "SELECT f.location, COUNT(*) n, COALESCE(SUM(f.size),0) b, MIN(a.at) t0, MAX(a.at) t1, MIN(a.dst) dst "
            "FROM actions a JOIN files f ON f.id=a.file_id WHERE a.plan_id=? AND a.status='moved' "
            "GROUP BY f.location ORDER BY f.location", (plan_id,)):
        ready_at = r["t1"] + days * 86400
        dst = r["dst"] or ""
        i = dst.lower().find("\\_co_quarantine\\")
        out.append({"location": r["location"], "vol": dst[:i] if i >= 0 else "", "files": r["n"], "bytes": r["b"],
                    "age_days": int((now - r["t0"]) // 86400), "ready": now >= ready_at,
                    "ready_on": fmt_dt(ready_at)})
    return out


# ---------------------------------------------------------------- Phase M: junk triage (read-only)
TRIAGE_PAGE = 60
TRIAGE_TABS = [("whatsapp", "WhatsApp"), ("facebook", "Facebook"), ("x", "X/Twitter"), ("social", "Other social"),
               ("screenshots", "Screenshots"), ("videos", "Downloaded videos"), ("nopeople", "No people"),
               ("all", "All"), ("kept", "Not junk (reviewed)")]
_TAB_SQL = {
    "whatsapp": "t.source='whatsapp'",
    "facebook": "t.source='facebook'",
    "x": "t.source='x'",
    "social": "t.source IN ('instagram','telegram','tiktok','snapchat')",
    "screenshots": "(t.source='screenshot' OR t.tags LIKE '%,screen,%')",
    "videos": "(f.kind='video' AND t.tags LIKE '%,downloaded,%')",
    "nopeople": "t.faces=0",
    "all": "1=1",
    "kept": "1=1",
}
# files already in a live cull plan are handled: they drop out of the lists
_CULLED = ("t.file_id NOT IN (SELECT pi.file_id FROM plan_items pi JOIN plan_kind k ON k.plan_id=pi.plan_id "
           "JOIN plans p ON p.id=pi.plan_id WHERE k.kind='cull' AND p.status IN ('draft','partial','applied'))")


def triage_ready(con: sqlite3.Connection) -> bool:
    return all(_has_table(con, t) for t in ("triage", "triage_selection", "triage_keep", "plan_kind"))


def triage_where(cfg: Config, flt: dict) -> tuple[str, list]:
    """WHERE clause (over triage t, files f, media m) for a tab + filters. Values are bound, never formatted."""
    tab = flt.get("tab") or "whatsapp"
    locs = list(cfg.locations)
    w = [_TAB_SQL.get(tab, "1=1"), "f.missing=0", f"f.location IN ({','.join('?' * len(locs))})", _CULLED]
    args: list = list(locs)
    w.append(("" if tab == "kept" else "NOT ") + "EXISTS (SELECT 1 FROM triage_keep k WHERE k.file_id=t.file_id)")
    if flt.get("loc") and flt["loc"] in cfg.locations:
        w.append("f.location=?")
        args.append(flt["loc"])
    if flt.get("q"):
        w.append("instr(lower(f.relpath), ?)>0")
        args.append(flt["q"].lower())
    if flt.get("min"):
        w.append("t.score>=?")
        args.append(int(flt["min"]))
    if flt.get("faces") == "yes":
        w.append("t.faces>0")
    elif flt.get("faces") == "no":
        w.append("t.faces=0")
    if flt.get("year"):
        w.append("substr(m.capture_dt,1,4)=?")
        args.append(str(flt["year"]))
    return " AND ".join(w), args


# CROSS JOIN pins triage as the outer table (SQLite otherwise drives the query from files by location, 1.7 M rows)
_TRI_FROM = "FROM triage t CROSS JOIN files f ON f.id=t.file_id LEFT JOIN media m ON m.file_id=t.file_id"


def triage_list(cfg: Config, con: sqlite3.Connection, flt: dict, page: int) -> tuple[list[dict], int, int]:
    """(rows of one page, matching files, matching bytes)."""
    where, args = triage_where(cfg, flt)
    n, b = con.execute(f"SELECT COUNT(*), COALESCE(SUM(f.size),0) {_TRI_FROM} WHERE {where}", args).fetchone()
    rows = []
    q = (f"SELECT t.file_id, t.source, t.score, t.faces, t.face_area, t.reasons, f.location, f.relpath, f.name, "
         f"f.kind, f.size, f.full_hash, f.hashed_mtime_ns, f.mtime_ns, m.capture_dt, m.date_source, m.duration_s, "
         f"m.width, m.height, (s.file_id IS NOT NULL) AS sel {_TRI_FROM} "
         f"LEFT JOIN triage_selection s ON s.file_id=t.file_id WHERE {where} "
         f"ORDER BY t.score DESC, t.file_id LIMIT ? OFFSET ?")
    for r in con.execute(q, args + [TRIAGE_PAGE, (max(1, page) - 1) * TRIAGE_PAGE]):
        loc = cfg.locations.get(r["location"])
        try:
            reasons = json.loads(r["reasons"] or "[]")
        except ValueError:
            reasons = []
        h = r["full_hash"] if r["full_hash"] and r["hashed_mtime_ns"] == r["mtime_ns"] else None
        rows.append({"id": r["file_id"], "source": r["source"], "score": r["score"], "faces": r["faces"],
                     "reasons": reasons, "location": r["location"], "name": r["name"], "kind": r["kind"],
                     "path": loc.full_path(r["relpath"]) if loc else r["relpath"], "size": r["size"],
                     "thumb": f"/thumb/{h}" if h else f"/thumb/file/{r['file_id']}",
                     "date": (r["capture_dt"] or "")[:10], "date_source": r["date_source"] or "",
                     "duration": r["duration_s"], "dims": f"{r['width']}x{r['height']}" if r["width"] else "",
                     "sel": bool(r["sel"]), "master": cfg.in_media_master(r["location"], r["relpath"])})
    return rows, n, b


def triage_ids(cfg: Config, con: sqlite3.Connection, flt: dict) -> list[int]:
    where, args = triage_where(cfg, flt)
    return [r[0] for r in con.execute(f"SELECT t.file_id {_TRI_FROM} WHERE {where}", args)]


_tab_cache: dict = {"v": None, "t": 0.0}
_tab_lock = threading.Lock()
TAB_TTL = 3600


def triage_tab_counts(cfg: Config, con: sqlite3.Connection) -> dict[str, int]:
    """Files per tab, in one pass (cached; cleared when a job finishes or 'not junk' changes)."""
    with _tab_lock:
        if _tab_cache["v"] is not None and time.time() - _tab_cache["t"] < TAB_TTL:
            return _tab_cache["v"]
    locs = list(cfg.locations)
    tabs = [k for k, _ in TRIAGE_TABS if k not in ("all", "kept")]
    sums = ", ".join(f"COALESCE(SUM(CASE WHEN nk AND {_TAB_SQL[k]} THEN 1 ELSE 0 END),0)" for k in tabs)
    q = (f"SELECT {sums}, COALESCE(SUM(nk),0), COALESCE(SUM(1-nk),0) FROM (SELECT t.source, t.tags, t.faces, "
         f"t.file_id, f.kind, NOT EXISTS (SELECT 1 FROM triage_keep k WHERE k.file_id=t.file_id) AS nk "
         f"FROM triage t CROSS JOIN files f ON f.id=t.file_id WHERE f.missing=0 "
         f"AND f.location IN ({','.join('?' * len(locs))}) AND {_CULLED}) t "
         f"CROSS JOIN files f ON f.id=t.file_id")
    vals = con.execute(q, locs).fetchone()
    out = dict(zip(tabs + ["all", "kept"], (int(v or 0) for v in vals)))
    with _tab_lock:
        _tab_cache.update(v=out, t=time.time())
    return out


def clear_triage_cache() -> None:
    with _tab_lock:
        _tab_cache.update(v=None, t=0.0)


def triage_years(con: sqlite3.Connection) -> list[str]:
    return [r[0] for r in con.execute(
        "SELECT DISTINCT substr(m.capture_dt,1,4) y FROM triage t JOIN media m ON m.file_id=t.file_id "
        "WHERE m.capture_dt IS NOT NULL ORDER BY y DESC") if r[0]]


def selection_totals(con: sqlite3.Connection) -> dict:
    n, b = con.execute("SELECT COUNT(*), COALESCE(SUM(f.size),0) FROM triage_selection s "
                       "CROSS JOIN files f ON f.id=s.file_id WHERE f.missing=0").fetchone()
    return {"n": n, "bytes": b, "gb": round(b / 1e9, 2)}


def selection_ids(con: sqlite3.Connection) -> list[int]:
    return [r[0] for r in con.execute("SELECT s.file_id FROM triage_selection s CROSS JOIN files f ON f.id=s.file_id "
                                      "WHERE f.missing=0 ORDER BY s.file_id")]


# ---------------------------------------------------------------- Phase M3: filing (read-only)
FILING_PAGE = 60
FILING_TABS = [("file", "To file"), ("needs", "Needs a date"), ("excluded", "Excluded"), ("filed", "Filed")]
_FIL_TAB_SQL = {"file": "p.role='file'", "needs": "p.role='needs_date'", "excluded": "p.role='excluded'",
                "filed": "c.status='copied'"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def filing_ready(con: sqlite3.Connection) -> bool:
    return all(_has_table(con, t) for t in ("file_plan_items", "file_copies", "plan_kind"))


def filing_plans(con: sqlite3.Connection) -> list[dict]:
    out = []
    for r in con.execute("SELECT p.id, p.created, p.status, p.scope_json FROM plans p JOIN plan_kind k "
                         "ON k.plan_id=p.id WHERE k.kind='file' ORDER BY p.created DESC"):
        try:
            sc = json.loads(r["scope_json"] or "{}")
        except ValueError:
            sc = {}
        out.append({"id": r["id"], "status": r["status"], "created": fmt_dt(r["created"]),
                    "name": sc.get("name") or "", "scope": sc})
    return out


def filing_summary(con: sqlite3.Connection, plan_id: str, scope: dict) -> dict:
    """Year table (to file), tab counts and totals of a filing plan."""
    years = [{"year": r[0], "files": r[1], "bytes": r[2] or 0} for r in con.execute(
        "SELECT fp.year, COUNT(*), SUM(fp.size) FROM file_plan_items fp JOIN plan_items p ON p.plan_id=fp.plan_id "
        "AND p.file_id=fp.file_id WHERE fp.plan_id=? AND p.role='file' GROUP BY fp.year ORDER BY fp.year", (plan_id,))]
    tabs = {"file": 0, "needs": 0, "excluded": 0}
    for role, n in con.execute(
            "SELECT p.role, COUNT(*) FROM file_plan_items fp JOIN plan_items p ON p.plan_id=fp.plan_id "
            "AND p.file_id=fp.file_id WHERE fp.plan_id=? GROUP BY p.role", (plan_id,)):
        tabs[{"file": "file", "needs_date": "needs", "excluded": "excluded"}.get(role, role)] = n
    tabs["filed"] = con.execute("SELECT COUNT(*) FROM file_copies WHERE plan_id=? AND status='copied'",
                                (plan_id,)).fetchone()[0]
    counts = scope.get("counts") or {}
    return {"years": years, "tabs": tabs, "file_n": counts.get("file", 0), "file_bytes": scope.get("file_bytes", 0),
            "dup_n": counts.get("dup_of_filed", 0), "dup_bytes": scope.get("dup_bytes", 0),
            "needs_n": tabs["needs"], "needs_bytes": scope.get("needs_date_bytes", 0), "excluded_n": tabs["excluded"],
            "skipped": scope.get("skipped") or {}}


def filing_list(cfg: Config, con: sqlite3.Connection, plan_id: str, flt: dict, page: int) -> tuple[list[dict], int]:
    """(one page of group representatives, total matching)."""
    w = ["fp.plan_id=?", _FIL_TAB_SQL.get(flt.get("tab") or "file", "p.role='file'")]
    args: list = [plan_id]
    if flt.get("year") and flt.get("tab") in ("file", "filed"):
        w.append("fp.year=?")
        args.append(int(flt["year"]))
    if flt.get("loc"):
        w.append("f.location=?")
        args.append(flt["loc"])
    if flt.get("q"):
        w.append("instr(lower(f.relpath), ?)>0")
        args.append(flt["q"].lower())
    frm = ("FROM file_plan_items fp JOIN plan_items p ON p.plan_id=fp.plan_id AND p.file_id=fp.file_id "
           "JOIN files f ON f.id=fp.file_id LEFT JOIN file_copies c ON c.plan_id=fp.plan_id AND c.file_id=fp.file_id")
    where = " AND ".join(w)
    n = con.execute(f"SELECT COUNT(*) {frm} WHERE {where}", args).fetchone()[0]
    q = (f"SELECT fp.*, p.role, f.location, f.relpath, f.name, f.kind, f.missing, c.status AS cstatus, "
         f"c.master_path, c.master_file_id, c.message AS cmessage, m.duration_s, m.width, m.height "
         f"{frm} LEFT JOIN media m ON m.file_id=fp.file_id WHERE {where} "
         f"ORDER BY fp.year, fp.capture_dt, f.location, f.relpath LIMIT ? OFFSET ?")
    mloc = cfg.media_master[0] if cfg.media_master else None
    rows = []
    for r in con.execute(q, args + [FILING_PAGE, (max(1, page) - 1) * FILING_PAGE]):
        loc = cfg.locations.get(r["location"])
        g = r["group_hash"]
        if _HEX64.match(g or ""):
            thumb = f"/thumb/{g}"
        elif r["master_file_id"] and r["cstatus"] == "copied":
            thumb = f"/thumb/file/{r['master_file_id']}"
        else:
            thumb = f"/thumb/file/{r['file_id']}"
        dest = ""
        if r["dest_relpath"] and mloc in cfg.locations:
            dest = cfg.locations[mloc].full_path(r["dest_relpath"])
        sug = (r["capture_dt"] or "")[:4]
        rows.append({"id": r["file_id"], "role": r["role"], "path": loc.full_path(r["relpath"]) if loc else r["relpath"],
                     "location": r["location"], "name": r["name"], "kind": r["kind"], "size": r["size"] or 0,
                     "date": r["capture_dt"] or "", "date_source": r["date_source"] or "", "year": r["year"],
                     "auto_year": r["auto_year"], "year_set": bool(r["year_set"]), "suggested": sug if sug.isdigit() else "",
                     "copies": r["copies"] or 1, "dest": dest, "filed": r["master_path"] if r["cstatus"] == "copied" else "",
                     "copy_note": r["cmessage"] or "", "thumb": thumb, "hash": g if _HEX64.match(g or "") else "",
                     "duration": r["duration_s"], "dims": f"{r['width']}x{r['height']}" if r["width"] else ""})
    return rows, n
