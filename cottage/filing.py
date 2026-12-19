"""Filing plans (Phase M3): put photos/videos that have no copy in the media master into
`<master>\\<YYYY>\\` by capture date.

This is the only code that writes into the master. It only ever creates NEW files directly below
`<master>\\<YYYY>\\` (and the year folder itself if missing); it never overwrites, renames or deletes an existing
master file. Per filed file: copy to a temporary name in the destination folder, flush + fsync + close, hash the
copy, compare with the source's full hash (and with the bytes read during the copy), re-check the source's
size/mtime, rename the temporary file to the final name without overwriting, then move the source to
`_CO_Quarantine` exactly like `apply` does (actions + manifest), so undo / restore / Empty quarantine work.

Plan model (plan_kind 'file'): one content group per distinct content outside the master. Its representative
(best copy by the keeper sort key) has role `file` (year known), `needs_date` (no reliable capture date) or
`excluded` (owner); the other copies of the same content have role `dup_of_filed` and are quarantined after the
representative was filed (their kept copy is the new master copy). Details per group in `file_plan_items`, the
copy made in the master in `file_copies`.

Restore of a filed item puts the original back (never over an existing file) and then removes the master copy
only if it is still exactly the copy that was made (size + hash), nothing else references it and no other copy
of the group is still quarantined by this plan; otherwise the master copy is kept and reported.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import sqlite3
import stat as stat_mod
import threading
import time
from collections import Counter, defaultdict

from blake3 import blake3

from . import apply as ap
from . import hashing
from .apply import PlanError
from .config import MEDIA_MASTER, Config, long_path
from .db import plan_kind
from .plan import _new_plan_id, _parent, _sort_key, bundle_dirs

# capture-date sources (dates.resolve_capture) that are reliable enough to file by; anything else
# (file-mtime, folder year, no metadata) puts the group on the "needs a date" list
STRONG_SOURCES = {"EXIF": 0, "EXIF-digitized": 1, "QuickTime": 2, "filename": 3, "EXIF-modified": 4}
MIN_YEAR = 1970
TMP_PREFIX = ".co_tmp_"
COPY_CHUNK = 1 << 20
MAX_NAME_TRIES = 10000
ACT_ROLES = ("file", "dup_of_filed")
FILE_ROLES = ("file", "needs_date", "excluded", "dup_of_filed")
ADJUST_OPS = ("set_year", "clear_year", "accept_suggested", "exclude", "include", "exclude_folder",
              "set_year_folder")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_IDS = 500


def _chunks(seq, n=_CHUNK_IDS):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _max_year() -> int:
    return dt.date.today().year


def _master(cfg: Config) -> tuple[str, str, str]:
    """(master location, lower-case relpath prefix, relpath as written in the config)."""
    if cfg.media_master is None:
        raise PlanError("no [media] master is configured (or its location is disabled)")
    return cfg.media_master[0], cfg.media_master[1], cfg.media_master_path


def _reachable(path: str) -> bool:
    try:
        return os.path.isdir(long_path(path))
    except OSError:
        return False


def _valid_full(r) -> str | None:
    h = r["full_hash"]
    return h if h and r["hashed_mtime_ns"] is not None and r["hashed_mtime_ns"] == r["mtime_ns"] else None


def _valid_partial(r) -> str | None:
    h = r["partial_hash"]
    return h if h and r["hashed_mtime_ns"] is not None and r["hashed_mtime_ns"] == r["mtime_ns"] else None


def id_key(r) -> str:
    """Group key of a file whose content is unique by size/partial hash (no full hash needed)."""
    return f"id:{r['id']}:{r['size']}:{r['mtime_ns']}"


# ---------------------------------------------------------------------------------------------- candidates
_COLS = ("f.id, f.location, f.relpath, f.name, f.ext, f.kind, f.size, f.mtime_ns, f.partial_hash, f.full_hash, "
         "f.hashed_mtime_ns")


def _excluded_ids(con: sqlite3.Connection) -> dict[int, str]:
    """Files that must not be filed: in a live cull plan, selected on the Triage page, or still pending in a
    partly applied filing plan."""
    out: dict[int, str] = {}
    for (fid,) in con.execute(
            "SELECT pi.file_id FROM plan_items pi JOIN plan_kind k ON k.plan_id=pi.plan_id JOIN plans p "
            "ON p.id=pi.plan_id WHERE k.kind='file' AND p.status='partial' "
            "AND pi.role IN ('file','dup_of_filed','needs_date')"):
        out[fid] = "pending in a partly applied filing plan"
    for (fid,) in con.execute("SELECT file_id FROM triage_selection"):
        out[fid] = "selected as junk on the Triage page"
    for (fid,) in con.execute(
            "SELECT pi.file_id FROM plan_items pi JOIN plan_kind k ON k.plan_id=pi.plan_id JOIN plans p "
            "ON p.id=pi.plan_id WHERE k.kind='cull' AND p.status IN ('draft','partial','applied') "
            "AND pi.role='cull'"):
        out[fid] = "in a delete (cull) plan"
    return out


def _reload(con: sqlite3.Connection, rows: list[dict]) -> None:
    """Refresh hash columns of the given rows from the catalogue (after a hashing stage)."""
    by_id = {r["id"]: r for r in rows}
    for ch in _chunks(by_id):
        for r in con.execute(f"SELECT id, partial_hash, full_hash, hashed_mtime_ns, mtime_ns, size FROM files "
                             f"WHERE id IN ({','.join('?' * len(ch))})", ch):
            d = by_id[r["id"]]
            if r["mtime_ns"] == d["mtime_ns"] and r["size"] == d["size"]:
                d.update(partial_hash=r["partial_hash"], full_hash=r["full_hash"], hashed_mtime_ns=r["hashed_mtime_ns"])
            else:  # rescanned meanwhile: its hashes no longer describe the row we hold
                d.update(partial_hash=None, full_hash=None, hashed_mtime_ns=None)


def collect(cfg: Config, con: sqlite3.Connection, location_names: list[str] | None = None, hash_runner=None,
            probe: bool = True, log=print, cancel: threading.Event | None = None) -> dict:
    """Find the filing candidates and group identical content. With `hash_runner(stage, rows)` the missing
    partial/full hashes are computed (size first, then partial, then full); without it nothing is written and
    files that would need hashing are counted as 'undetermined'. probe=False: no file-system access at all.

    Returns {'groups': [{'key', 'members'}], 'media': {file_id: row}, 'stats': Counter, 'locations': [...]}"""
    mloc, mpref, _ = _master(cfg)
    names = [l.name for l in cfg.select(location_names)]
    reach = []
    for n in names:
        if not probe or _reachable(cfg.locations[n].root):
            reach.append(n)
        else:
            log(f"[file-plan] skipping {n}: {cfg.locations[n].root} is not reachable")
    stats: Counter = Counter()
    kinds = list(cfg.media_kinds)
    cands: list[dict] = []
    if reach and kinds:
        excl = _excluded_ids(con)
        bundles = bundle_dirs(cfg, con)
        q = (f"SELECT {_COLS} FROM files f WHERE f.missing=0 AND f.size>0 AND f.kind IN ({','.join('?' * len(kinds))}) "
             f"AND f.location IN ({','.join('?' * len(reach))})")
        for r in con.execute(q, kinds + reach):
            r = dict(r)
            role = cfg.role_of(r["location"], r["relpath"], r["kind"])
            if role == MEDIA_MASTER:
                continue
            if role != "target":
                stats[f"not filed: {role} path"] += 1
                continue
            full = cfg.locations[r["location"]].full_path(r["relpath"])
            if ap._in_quarantine_tree(full):
                stats["not filed: inside a quarantine folder"] += 1
            elif (r["location"], _parent(r["relpath"])) in bundles or cfg.in_bundle_path(r["relpath"]):
                stats["not filed: in an app/help/web folder"] += 1
            elif r["id"] in excl:
                stats["not filed: " + excl[r["id"]]] += 1
            else:
                cands.append(r)
    # every file in the master (any kind): content already there is never filed again
    pre = mpref + "\\"
    master = [dict(r) for r in con.execute(
        f"SELECT {_COLS} FROM files f WHERE f.missing=0 AND f.size>0 AND f.location=? "
        f"AND substr(lower(f.relpath),1,?)=?", (mloc, len(pre), pre))]

    def run(stage: str, rows: list[dict]) -> bool:
        todo = [r for r in rows if (_valid_partial(r) if stage == "partial" else _valid_full(r)) is None]
        if not todo:
            return True
        if hash_runner is None:
            stats[f"files needing a {stage} hash (not computed)"] += len(todo)
            return True
        log(f"[file-plan] {len(todo):,} files need a {stage} hash")
        hash_runner(stage, todo)
        _reload(con, todo)
        return not (cancel is not None and cancel.is_set())

    msizes = Counter(m["size"] for m in master)
    csizes = Counter(c["size"] for c in cands)
    need_p = [c for c in cands if c["size"] in msizes or csizes[c["size"]] > 1]
    mneed_p = [m for m in master if m["size"] in csizes]
    if not run("partial", need_p + mneed_p):
        return {"cancelled": True}
    pg: dict[tuple, list[list]] = defaultdict(lambda: [[], []])
    for c in need_p:
        p = _valid_partial(c)
        if p:
            pg[(c["size"], p)][0].append(c)
    for m in mneed_p:
        p = _valid_partial(m)
        if p and (m["size"], p) in pg:
            pg[(m["size"], p)][1].append(m)
    need_f = []
    for cs, ms in pg.values():
        if ms or len(cs) > 1:
            need_f += cs + ms
    if not run("full", need_f):
        return {"cancelled": True}
    master_full = {h for m in master if (h := _valid_full(m))}
    # sizes whose master copies could not all be partially hashed: such candidates cannot be compared
    m_unknown_p = {m["size"] for m in mneed_p if _valid_partial(m) is None}

    groups: dict[str, list[dict]] = defaultdict(list)
    need_p_ids = {c["id"] for c in need_p}
    undetermined = "undetermined: hash needed" if hash_runner is None else "not filed: could not be hashed"
    for c in cands:
        if c["id"] in need_p_ids:
            p = _valid_partial(c)
            if p is None or c["size"] in m_unknown_p:
                stats[undetermined] += 1
                continue
            cs, ms = pg[(c["size"], p)]
            if ms or len(cs) > 1:
                h = _valid_full(c)
                if h is None or any(_valid_full(m) is None for m in ms):
                    stats[undetermined] += 1
                    continue
                if h in master_full:
                    stats["not filed: identical content already in the master"] += 1
                    continue
                groups[h].append(c)
                continue
        h = _valid_full(c)
        if h and h in master_full:  # cannot happen for a size absent from the master; kept as a guard
            stats["not filed: identical content already in the master"] += 1
            continue
        groups[h or id_key(c)].append(c)
    media: dict[int, dict] = {}
    ids = [c["id"] for ms in groups.values() for c in ms]
    for ch in _chunks(ids):
        for r in con.execute(f"SELECT file_id, capture_dt, date_source, read_mtime_ns FROM media "
                             f"WHERE file_id IN ({','.join('?' * len(ch))})", ch):
            media[r["file_id"]] = dict(r)
    return {"groups": [{"key": k, "members": v} for k, v in groups.items()], "media": media, "stats": stats,
            "locations": reach}


def date_of(cfg: Config, members: list[dict], rep: dict, media: dict) -> dict:
    """Capture date of a content group: the most reliable date of any copy (all copies hold the same bytes,
    so EXIF agrees; names and folders may differ). Returns {capture_dt, date_source, auto_year (None = needs
    a date), why}."""
    best = None
    for m in members:
        md = media.get(m["id"])
        if not md or md["read_mtime_ns"] != m["mtime_ns"] or not md["capture_dt"]:
            continue
        pr = STRONG_SOURCES.get(md["date_source"])
        if pr is None:
            continue
        k = (pr, m is not rep, _sort_key(cfg, m))
        if best is None or k < best[0]:
            best = (k, md)
    if best is not None:
        md = best[1]
        try:
            y = int(md["capture_dt"][:4])
        except (TypeError, ValueError):
            y = None
        if y is not None and MIN_YEAR <= y <= _max_year():
            return {"capture_dt": md["capture_dt"], "date_source": md["date_source"], "auto_year": y, "why": ""}
        return {"capture_dt": md["capture_dt"], "date_source": md["date_source"], "auto_year": None,
                "why": f"date {md['capture_dt'][:10]} is outside {MIN_YEAR}..{_max_year()}"}
    md = media.get(rep["id"])
    if md and md["read_mtime_ns"] == rep["mtime_ns"] and md["capture_dt"]:
        return {"capture_dt": md["capture_dt"], "date_source": md["date_source"], "auto_year": None,
                "why": f"only a weak date ({md['date_source']})"}
    try:
        mt = dt.datetime.fromtimestamp(rep["mtime_ns"] / 1e9).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        mt = None
    return {"capture_dt": mt, "date_source": "file-mtime", "auto_year": None,
            "why": "no photo/video metadata read (run Media dates)" if not md else "metadata is out of date"}


# ---------------------------------------------------------------------------------------------- build
def make_file_plan(cfg: Config, con: sqlite3.Connection, location_names: list[str] | None = None,
                   name: str | None = None, cancel: threading.Event | None = None) -> str | None:
    """Build a draft filing plan (hashes candidates as needed). Returns the plan id, None if cancelled."""
    mloc, _mpref, mpath = _master(cfg)
    mroot = cfg.media_master_root()
    if not _reachable(mroot):
        raise PlanError(f"the media master {mroot} is not reachable; no filing plan made")

    def hash_runner(stage, rows):
        items = [(r["id"], r["location"], r["relpath"], r["size"], r["mtime_ns"]) for r in rows]
        hashing._run_stage(cfg, con, stage, items, cancel)

    res = collect(cfg, con, location_names, hash_runner, cancel=cancel)
    if res.get("cancelled") or (cancel is not None and cancel.is_set()):
        print("[file-plan] cancelled: no plan created (hashes computed so far are kept)")
        return None
    pid = _new_plan_id(con)
    now = time.time()
    fpi, items = [], []
    for g in res["groups"]:
        ms = sorted(g["members"], key=lambda r: _sort_key(cfg, r))
        rep = ms[0]
        d = date_of(cfg, ms, rep, res["media"])
        fpi.append((pid, rep["id"], g["key"], d["capture_dt"], d["date_source"], d["auto_year"], d["auto_year"],
                    len(ms), rep["size"]))
        for m in ms:
            items.append((pid, g["key"], m["id"], "file" if m is rep else "dup_of_filed", d["why"] or None))
    con.execute("INSERT INTO plans(id, created, scope_json, status) VALUES (?,?,?,'draft')",
                (pid, now, json.dumps({"kind": "file", "name": name, "locations": res["locations"]})))
    con.execute("INSERT INTO plan_kind(plan_id, kind) VALUES (?, 'file')", (pid,))
    con.executemany("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)", items)
    con.executemany("INSERT INTO file_plan_items(plan_id, file_id, group_hash, capture_dt, date_source, auto_year, "
                    "year, copies, size) VALUES (?,?,?,?,?,?,?,?,?)", fpi)
    scope = _refresh(cfg, con, pid, skipped=dict(res["stats"]))
    con.commit()
    c = scope["counts"]
    print(f"filing plan {pid}: {c.get('file', 0):,} files to file into {mpath} "
          f"({scope['file_bytes'] / 1e9:.2f} GB), {c.get('dup_of_filed', 0):,} identical copies to quarantine "
          f"({scope['dup_bytes'] / 1e9:.2f} GB), {c.get('needs_date', 0):,} need a date")
    for y, (n, b) in sorted(scope["by_year"].items()):
        print(f"  {y}: {n:,} files, {b / 1e9:.2f} GB")
    for k, v in sorted(res["stats"].items()):
        print(f"  {k}: {v:,}")
    return pid


def _taken_names(cfg: Config, con: sqlite3.Connection, years: set[int]) -> dict[int, set[str]]:
    """Lower-case names that exist (catalogue or disk) directly in <master>\\<year>\\ for each year."""
    mloc, mpref, _ = _master(cfg)
    out: dict[int, set[str]] = {y: set() for y in years}
    pre = mpref + "\\"
    for (rel,) in con.execute("SELECT relpath FROM files WHERE location=? AND missing=0 AND substr(lower(relpath),1,?)=?",
                              (mloc, len(pre), pre)):
        rest = rel[len(pre):].split("\\")
        if len(rest) == 2 and rest[0].isdigit() and int(rest[0]) in out:
            out[int(rest[0])].add(rest[1].lower())
    mroot = cfg.media_master_root()
    for p in _quarantined_master_paths(cfg, con):
        rest = p[len(mroot.lower().rstrip("\\")) + 1:].split("\\")
        if len(rest) == 2 and rest[0].isdigit() and int(rest[0]) in out:
            out[int(rest[0])].add(rest[1])
    for y in years:
        try:
            out[y].update(n.lower() for n in os.listdir(long_path(f"{mroot}\\{y}")))
        except OSError:
            pass
    return out


def _quarantined_master_paths(cfg: Config, con: sqlite3.Connection) -> set[str]:
    """Lower-case full paths of master files that some plan moved to quarantine and that can still be restored:
    a new file must not take such a name (the restore would be blocked, and the catalogue row reused)."""
    pre = cfg.media_master_root().lower().rstrip("\\") + "\\"
    return {r[0].lower() for r in con.execute(
        "SELECT src FROM actions WHERE status='moved' AND lower(substr(src,1,?))=?", (len(pre), pre))}


def numbered(name: str, n: int) -> str:
    stem, ext = os.path.splitext(name)
    return name if n <= 1 else f"{stem} ({n}){ext}"


def _refresh(cfg: Config, con: sqlite3.Connection, plan_id: str, skipped: dict | None = None) -> dict:
    """Recompute roles (from year / excluded), destination names and the plan totals. No commit."""
    mloc, _mpref, mpath = _master(cfg)
    reps = [dict(r) for r in con.execute(
        "SELECT fp.*, f.name, f.relpath, f.location FROM file_plan_items fp JOIN files f ON f.id=fp.file_id "
        "WHERE fp.plan_id=?", (plan_id,))]
    role_of_group: dict[str, tuple[str, int]] = {}
    for r in reps:
        role = "excluded" if r["excluded"] else ("file" if r["year"] else "needs_date")
        r["_role"] = role
        role_of_group[r["group_hash"]] = (role, r["file_id"])
    # destination names: per year, in date order; never a name that exists in the folder (catalogue or disk)
    filing = sorted((r for r in reps if r["_role"] == "file"),
                    key=lambda r: (r["year"], r["capture_dt"] or "", r["location"], r["relpath"].lower()))
    taken = _taken_names(cfg, con, {r["year"] for r in filing}) if filing else {}
    dest: dict[int, str | None] = {r["file_id"]: None for r in reps}
    for r in filing:
        used = taken[r["year"]]
        n = 1
        while numbered(r["name"], n).lower() in used:
            n += 1
        nm = numbered(r["name"], n)
        used.add(nm.lower())
        dest[r["file_id"]] = f"{mpath}\\{r['year']}\\{nm}"
    con.executemany("UPDATE file_plan_items SET dest_relpath=? WHERE plan_id=? AND file_id=?",
                    [(v, plan_id, k) for k, v in dest.items()])
    upd = []
    for r in con.execute("SELECT file_id, group_hash, role, reason FROM plan_items WHERE plan_id=?", (plan_id,)):
        grole, rep_id = role_of_group.get(r["group_hash"], ("excluded", None))
        if r["file_id"] == rep_id:
            role = grole
            reason = {"file": "filed into its capture year", "needs_date": "needs a date before it can be filed",
                      "excluded": "excluded by the owner"}[grole]
        else:
            role = {"file": "dup_of_filed", "needs_date": "needs_date", "excluded": "excluded"}[grole]
            reason = f"identical copy of file {rep_id}: quarantined after that file is filed"
        if role != r["role"] or reason != r["reason"]:
            upd.append((role, reason, plan_id, r["file_id"]))
    con.executemany("UPDATE plan_items SET role=?, reason=? WHERE plan_id=? AND file_id=?", upd)
    counts: Counter = Counter()
    by_bytes: Counter = Counter()
    by_loc: Counter = Counter()
    for r in con.execute("SELECT p.role, f.size, f.location FROM plan_items p JOIN files f ON f.id=p.file_id "
                         "WHERE p.plan_id=?", (plan_id,)):
        counts[r["role"]] += 1
        by_bytes[r["role"]] += r["size"]
        if r["role"] in ACT_ROLES:
            by_loc[r["location"]] += r["size"]
    by_year: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for r in filing:
        by_year[r["year"]][0] += 1
        by_year[r["year"]][1] += r["size"] or 0
    old = con.execute("SELECT scope_json FROM plans WHERE id=?", (plan_id,)).fetchone()
    scope = json.loads(old[0] or "{}") if old else {}
    scope.update({"kind": "file", "groups": len(reps), "counts": dict(counts), "file_bytes": by_bytes["file"],
                  "dup_bytes": by_bytes["dup_of_filed"], "needs_date_bytes": by_bytes["needs_date"],
                  "reclaimable_bytes": by_bytes["dup_of_filed"], "moved_by_location": dict(by_loc),
                  "by_year": {str(k): v for k, v in sorted(by_year.items())}})
    if skipped is not None:
        scope["skipped"] = skipped
    con.execute("UPDATE plans SET scope_json=? WHERE id=?", (json.dumps(scope), plan_id))
    scope["by_year"] = {int(k): v for k, v in scope["by_year"].items()}
    return scope


# ---------------------------------------------------------------------------------------------- adjust (draft)
def _check_adjustable(con: sqlite3.Connection, plan_id: str) -> None:
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    try:
        plan = con.execute("SELECT status FROM plans WHERE id=?", (plan_id,)).fetchone()
        if plan is None:
            raise PlanError(f"no such plan {plan_id}")
        if plan_kind(con, plan_id) != "file":
            raise PlanError(f"plan {plan_id} is not a filing plan")
        if plan["status"] != "draft":
            raise PlanError(f"refusing: plan {plan_id} has status {plan['status']!r}; only draft plans can be adjusted")
        if con.execute("SELECT 1 FROM actions WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone():
            raise PlanError(f"refusing: plan {plan_id} already has actions; build a new filing plan")
    except PlanError:
        con.rollback()
        raise


def _reps_of(con: sqlite3.Connection, plan_id: str, file_ids) -> list[int]:
    """Representative file ids of the groups the given files (any copy) belong to."""
    ids = sorted({int(i) for i in file_ids or []})
    out: set[int] = set()
    for ch in _chunks(ids):
        out.update(r[0] for r in con.execute(
            "SELECT fp.file_id FROM plan_items p JOIN file_plan_items fp ON fp.plan_id=p.plan_id "
            f"AND fp.group_hash=p.group_hash WHERE p.plan_id=? AND p.file_id IN ({','.join('?' * len(ch))})",
            [plan_id] + ch))
    return sorted(out)


def _reps_in_folder(cfg: Config, con: sqlite3.Connection, plan_id: str, location: str, folder: str,
                    any_member: bool) -> list[int]:
    from .adjust import _norm_folder
    if location not in cfg.locations:
        raise PlanError(f"unknown location {location!r}")
    f = _norm_folder(cfg, location, folder).lower()
    rows = con.execute(
        "SELECT p.file_id, p.group_hash, f.relpath, (fp.file_id IS NOT NULL) AS rep FROM plan_items p "
        "JOIN files f ON f.id=p.file_id LEFT JOIN file_plan_items fp ON fp.plan_id=p.plan_id AND fp.file_id=p.file_id "
        "WHERE p.plan_id=? AND f.location=?", (plan_id, location)).fetchall()
    hit = [r for r in rows if (any_member or r["rep"]) and (f == "" or r["relpath"].lower().startswith(f + "\\"))]
    return _reps_of(con, plan_id, [r["file_id"] for r in hit])


def _year(v) -> int:
    try:
        y = int(v)
    except (TypeError, ValueError):
        raise PlanError("year must be a number") from None
    if not MIN_YEAR <= y <= _max_year():
        raise PlanError(f"year must be between {MIN_YEAR} and {_max_year()}")
    return y


def adjust_plan(cfg: Config, con: sqlite3.Connection, plan_id: str, op: str, file_ids=None, year=None,
                location: str | None = None, folder: str | None = None) -> str:
    """Change a draft filing plan. Ops: set_year / clear_year / accept_suggested / exclude / include (file ids,
    any copy of a group selects the group), exclude_folder (every group with a copy in that folder or below),
    set_year_folder (groups whose representative is in that folder or below)."""
    if op not in ADJUST_OPS:
        raise PlanError(f"unknown filing adjustment {op!r}")
    y = _year(year) if op in ("set_year", "set_year_folder") else None
    _check_adjustable(con, plan_id)
    try:
        if op == "exclude_folder":
            reps = _reps_in_folder(cfg, con, plan_id, location or "", folder or "", any_member=True)
        elif op == "set_year_folder":
            if not (folder or "").strip():
                raise PlanError("give a folder (setting one year for a whole drive is refused)")
            reps = _reps_in_folder(cfg, con, plan_id, location or "", folder or "", any_member=False)
        else:
            reps = _reps_of(con, plan_id, file_ids)
        if not reps:
            raise PlanError("nothing selected (no file of this plan matches)")
        args = [(plan_id, r) for r in reps]
        if op in ("set_year", "set_year_folder"):
            con.executemany(f"UPDATE file_plan_items SET year={y}, year_set=1, excluded=0 WHERE plan_id=? AND file_id=?",
                            args)
        elif op == "clear_year":
            con.executemany("UPDATE file_plan_items SET year=auto_year, year_set=0 WHERE plan_id=? AND file_id=?", args)
        elif op == "accept_suggested":
            lo, hi = MIN_YEAR, _max_year()
            con.executemany(
                "UPDATE file_plan_items SET year=CAST(substr(capture_dt,1,4) AS INTEGER), year_set=1 WHERE plan_id=? "
                f"AND file_id=? AND year IS NULL AND CAST(substr(capture_dt,1,4) AS INTEGER) BETWEEN {lo} AND {hi}",
                args)
        elif op in ("exclude", "exclude_folder"):
            con.executemany("UPDATE file_plan_items SET excluded=1 WHERE plan_id=? AND file_id=?", args)
        elif op == "include":
            con.executemany("UPDATE file_plan_items SET excluded=0 WHERE plan_id=? AND file_id=?", args)
        _refresh(cfg, con, plan_id)
        con.commit()
    except BaseException:
        con.rollback()
        raise
    msg = f"{op}: {len(reps):,} group(s)" + (f" -> {y}" if y else "")
    print(f"filing plan {plan_id}: {msg}")
    return msg


# ---------------------------------------------------------------------------------------------- apply
def _copy_data(src: str, tmp: str) -> str:
    """Copy src into the NEW file tmp (O_EXCL), flush + fsync, close. Returns the hash of the bytes written."""
    h = blake3()
    fd = os.open(long_path(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0))
    fo = os.fdopen(fd, "wb")
    try:
        with open(long_path(src), "rb") as fi:
            while chunk := fi.read(COPY_CHUNK):
                h.update(chunk)
                fo.write(chunk)
        fo.flush()
        os.fsync(fo.fileno())
    finally:
        fo.close()
    return h.hexdigest()


def _rename_noreplace(a: str, b: str) -> None:
    """Rename that never replaces an existing file (raises FileExistsError)."""
    if os.name == "nt":  # MoveFileEx without MOVEFILE_REPLACE_EXISTING: fails if b exists
        os.rename(long_path(a), long_path(b))
    else:  # pragma: no cover - the app runs on Windows
        os.link(a, b)
        os.remove(a)


def _remove_own_tmp(path: str) -> None:
    """Remove a temporary file this module made (name .co_tmp_<plan>_<file id>); never anything else."""
    if not os.path.basename(path).startswith(TMP_PREFIX):
        raise PlanError(f"refusing to remove {path}: not a filing temporary file")
    st = ap._lstat(path)
    if st is not None and stat_mod.S_ISREG(st.st_mode) and not ap._is_link(st):
        os.remove(long_path(path))


def _master_copy_of(cfg: Config, con: sqlite3.Connection, h: str) -> str | None:
    """Path of a catalogued master file with this content, if any."""
    mloc, mpref, _ = _master(cfg)
    for r in con.execute("SELECT relpath, mtime_ns, hashed_mtime_ns FROM files WHERE full_hash=? AND missing=0 "
                         "AND location=?", (h, mloc)):
        if r["hashed_mtime_ns"] == r["mtime_ns"] and cfg.in_media_master(mloc, r["relpath"]):
            return cfg.locations[mloc].full_path(r["relpath"])
    return None


_RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$"} | {f"{d}{i}" for d in ("com", "lpt") for i in range(10)}
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str) -> bool:
    """A plain Windows file name that cannot address anything but a new file in the destination folder: no
    separators, ':' (alternate data streams), wildcards or control characters, no trailing dot/space (which
    Win32 strips, so the name would differ from the one checked), not '.'/'..', not a reserved device name."""
    if not name or name in (".", "..") or name[-1] in ". " or _BAD_CHARS.search(name):
        return False
    return name.split(".", 1)[0].rstrip(" ").lower() not in _RESERVED and not name.startswith(TMP_PREFIX)


def _dest_dir_ok(cfg: Config, dest_relpath: str, year) -> bool:
    _mloc, mpref, _ = _master(cfg)
    parts = dest_relpath.split("\\")
    try:
        y = int(year)
    except (TypeError, ValueError):
        return False
    return (MIN_YEAR <= y <= _max_year() and len(parts) >= 3 and "\\".join(parts[:-2]).lower() == mpref
            and parts[-2] == str(y) and "/" not in dest_relpath and safe_name(parts[-1]))


class _Ctx:
    def __init__(self, cfg: Config, con: sqlite3.Connection, plan_id: str, dry_run: bool):
        self.cfg, self.con, self.pid, self.dry = cfg, con, plan_id, dry_run
        self.mloc, self.mpref, self.mpath = _master(cfg)
        self.loc = cfg.locations[self.mloc]
        self.reserved: set[str] = set()       # dry run: master paths claimed by earlier items of this run
        self.would: dict[str, str] = {}       # dry run: group -> master path it would be filed as
        self.reserved |= _quarantined_master_paths(cfg, con)  # restorable master files keep their names


def _copy_row(con: sqlite3.Connection, plan_id: str, file_id: int):
    return con.execute("SELECT * FROM file_copies WHERE plan_id=? AND file_id=?", (plan_id, file_id)).fetchone()


def _group_copy(con: sqlite3.Connection, plan_id: str, group_hash: str):
    return con.execute("SELECT * FROM file_copies WHERE plan_id=? AND group_hash=? AND status='copied'",
                       (plan_id, group_hash)).fetchone()


def _free_name(c: _Ctx, dest_dir: str, name: str, h: str | None, size: int) -> tuple[str | None, str]:
    """First free path dest_dir\\name, dest_dir\\name (2)... An existing file with the same content means the
    content is already in the master: (None, why)."""
    for n in range(1, MAX_NAME_TRIES):
        p = f"{dest_dir}\\{numbered(name, n)}"
        if p.lower() in c.reserved:
            continue
        st = ap._lstat(p)
        if st is None:
            return p, ""
        if (h is not None and stat_mod.S_ISREG(st.st_mode) and st.st_size == size
                and ap._full_hash(p) == h):
            return None, f"identical file already in the master: {p} (not filed)"
    return None, "no free file name in the destination folder"


def _verify_master_copy(row) -> str:
    """'' if the master copy recorded in file_copies still is the copy that was made, else why not."""
    p = row["master_path"]
    st = ap._lstat(p)
    if st is None:
        return "master copy missing"
    if not stat_mod.S_ISREG(st.st_mode) or ap._is_link(st):
        return "master copy is not a regular file"
    if st.st_size != row["size"]:
        return "master copy size changed"
    if st.st_mtime_ns != row["mtime_ns"] and ap._full_hash(p) != row["full_hash"]:
        return "master copy changed (hash differs)"
    return ""


def _catalogue_copy(c: _Ctx, it, rel: str, h: str, fst) -> int:
    """Record the new master file in the catalogue (and its photo/video metadata). No commit."""
    try:
        ph = hashing.partial_hash(c.loc.full_path(rel), fst.st_size, c.cfg.partial_bytes)
    except OSError:
        ph = None
    name = rel.rsplit("\\", 1)[-1]
    c.con.execute(
        "INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, ctime_ns, partial_hash, full_hash, "
        "hashed_mtime_ns, missing) VALUES (?,?,?,?,?,?,?,?,?,?,?,0) ON CONFLICT(location, relpath) DO UPDATE SET "
        "name=excluded.name, ext=excluded.ext, kind=excluded.kind, size=excluded.size, mtime_ns=excluded.mtime_ns, "
        "ctime_ns=excluded.ctime_ns, partial_hash=excluded.partial_hash, full_hash=excluded.full_hash, "
        "hashed_mtime_ns=excluded.hashed_mtime_ns, missing=0",
        (c.mloc, rel, name, os.path.splitext(name)[1].lower(), it["kind"], fst.st_size, fst.st_mtime_ns,
         getattr(fst, "st_ctime_ns", None), ph if ph else None, h, fst.st_mtime_ns))
    mid = c.con.execute("SELECT id FROM files WHERE location=? AND relpath=?", (c.mloc, rel)).fetchone()[0]
    c.con.execute("DELETE FROM media WHERE file_id=?", (mid,))
    c.con.execute(
        "INSERT INTO media(file_id, capture_dt, date_source, make, model, width, height, duration_s, orientation, "
        "raw_json, read_mtime_ns) SELECT ?, capture_dt, date_source, make, model, width, height, duration_s, "
        "orientation, raw_json, ? FROM media WHERE file_id=? AND read_mtime_ns=?",
        (mid, fst.st_mtime_ns, it["id"], it["mtime_ns"]))
    return mid


def _set_row(c: _Ctx, it, **kw) -> None:
    cols = ", ".join(f"{k}=?" for k in kw)
    c.con.execute(f"UPDATE file_copies SET {cols}, at=? WHERE plan_id=? AND file_id=?",
                  list(kw.values()) + [time.time(), c.pid, it["id"]])
    c.con.commit()


def _file_one(c: _Ctx, it) -> tuple[str, str, str | None]:
    """File one representative: copy into the master, verify, then quarantine the original."""
    cfg = c.cfg
    loc, rel = it["location"], it["relpath"]
    if not cfg.is_media(it["kind"]):
        return "skipped", f"kind {it['kind']!r}: only photos/videos are filed", None
    role = cfg.role_of(loc, rel, it["kind"])
    if role != "target":
        return "skipped", f"location role is {role}: only target photos/videos outside the master are filed", None
    src = cfg.locations[loc].full_path(rel)
    qdst = ap._quarantine_dst(src, c.pid, loc, rel)
    if ap._in_quarantine_tree(src):
        return "skipped", "source is inside a quarantine folder", None
    dest_rel = it["dest_relpath"]
    if dest_rel and not safe_name(dest_rel.rsplit("\\", 1)[-1]):
        return "skipped", "file name is not safe to create in the master (rename it, then rescan)", None
    if not dest_rel or not _dest_dir_ok(cfg, dest_rel, it["year"]):
        return "skipped", "no valid destination in the master (set a year)", None
    g = it["group_hash"]
    row = None if c.dry else _copy_row(c.con, c.pid, it["id"])
    if row is not None and row["status"] == "copying":
        row = _recover(c, it, row)
    if row is not None and row["status"] == "copied":
        return _quarantine_filed(c, it, src, qdst, row, resumed=True)

    sst = ap._stat(src)
    if sst is None:
        return "skipped", "source missing", None
    if not stat_mod.S_ISREG(sst.st_mode):
        return "skipped", "source is not a regular file", None
    if sst.st_size != it["size"] or sst.st_mtime_ns != it["mtime_ns"]:
        return "skipped", "source changed since it was catalogued (rescan, then build a new filing plan)", None
    known = ap._valid_hash(it)
    want = g if _HEX64.match(g or "") else None
    if want is None and g != id_key(it):
        return "skipped", "file changed since the plan was made (build a new filing plan)", None
    if known is not None and want is not None and known != want:
        return "skipped", "catalogue hash differs from the plan (modified since planning)", None
    if ap._lstat(qdst) is not None:
        return "skipped", "quarantine destination exists", None
    dest_dir = c.loc.full_path(dest_rel.rsplit("\\", 1)[0])
    name = dest_rel.rsplit("\\", 1)[1]
    if c.dry:
        # read-only: no hashing of large sources, nothing written anywhere
        other = _master_copy_of(cfg, c.con, known or want) if (known or want) else None
        if other:
            return "skipped", f"identical content is already in the master: {other} (not filed)", known or want
        final, why = _free_name(c, dest_dir, name, None, it["size"])
        if final is None:
            return "skipped", why, None
        c.reserved.add(final.lower())
        c.would[g] = final
        note = "" if final.lower().endswith("\\" + name.lower()) else f" (planned name {name} is taken now)"
        return "would file", f"as {final}{note}", known or want
    # hash the source first (catalogue hash only if it is valid for this exact size/mtime)
    h = known or ap._full_hash(src)
    if want is not None and h != want:
        return "skipped", "source hash differs from the plan (modified since planning)", None
    if ap._sig(ap._stat(src)) != ap._sig(sst):
        return "skipped", "source changed while it was hashed", None
    other = _master_copy_of(cfg, c.con, h)
    if other:
        return "skipped", f"identical content is already in the master: {other} (not filed)", h
    final, why = _free_name(c, dest_dir, name, h, it["size"])
    if final is None:
        return "skipped", why, h
    os.makedirs(long_path(dest_dir), exist_ok=True)
    tmp = f"{dest_dir}\\{TMP_PREFIX}{c.pid}_{it['id']}"
    _remove_own_tmp(tmp)  # left by an interrupted run of this plan
    c.con.execute("INSERT OR REPLACE INTO file_copies(plan_id, file_id, group_hash, tmp_path, master_path, "
                  "master_relpath, size, full_hash, status, message, at) VALUES (?,?,?,?,?,?,?,?,'copying',NULL,?)",
                  (c.pid, it["id"], g, tmp, final, None, it["size"], h, time.time()))
    c.con.commit()
    try:
        hs = _copy_data(src, tmp)
        os.utime(long_path(tmp), ns=(sst.st_atime_ns, sst.st_mtime_ns))
        tst = ap._stat(tmp)
        hc = ap._full_hash(tmp)
        s2 = ap._stat(src)
    except BaseException as e:
        _remove_own_tmp(tmp)
        _set_row(c, it, status="failed", message=f"copy failed: {type(e).__name__}: {e}"[:500])
        raise
    problem = ""
    if tst is None or tst.st_size != it["size"]:
        problem = "the copy has the wrong size"
    elif hs != h or hc != h:
        problem = "hash mismatch: the copy differs from the source"
    elif ap._sig(s2) != ap._sig(sst):
        problem = "source changed during the copy"
    if problem:
        _remove_own_tmp(tmp)
        _set_row(c, it, status="failed", message=problem)
        return "failed", problem + " (copy removed, original untouched)", h
    for _ in range(50):
        _set_row(c, it, master_path=final)
        try:
            _rename_noreplace(tmp, final)
            break
        except FileExistsError:  # someone made a file with that name meanwhile: never overwrite
            final, why = _free_name(c, dest_dir, name, h, it["size"])
            if final is None:
                _remove_own_tmp(tmp)
                _set_row(c, it, status="failed", message=why)
                return "skipped", why, h
    else:
        _remove_own_tmp(tmp)
        _set_row(c, it, status="failed", message="could not find a free name")
        return "failed", "could not find a free name", h
    return _after_rename(c, it, src, qdst, final, h)


def _after_rename(c: _Ctx, it, src: str, qdst: str, final: str, h: str):
    fst = ap._stat(final)
    mrel = c.mpath + final[len(c.loc.full_path(c.mpath)):]
    mid = _catalogue_copy(c, it, mrel, h, fst)
    c.con.execute("UPDATE file_copies SET status='copied', master_path=?, master_relpath=?, master_file_id=?, "
                  "mtime_ns=?, message=NULL, at=? WHERE plan_id=? AND file_id=?",
                  (final, mrel, mid, fst.st_mtime_ns, time.time(), c.pid, it["id"]))
    c.con.commit()
    return _quarantine_filed(c, it, src, qdst, _copy_row(c.con, c.pid, it["id"]), resumed=False)


def _recover(c: _Ctx, it, row):
    """A run stopped while copying: adopt a completed rename, otherwise clean up the temporary file."""
    final = row["master_path"]
    st = ap._lstat(final) if final else None
    if (st is not None and stat_mod.S_ISREG(st.st_mode) and st.st_size == row["size"] and row["full_hash"]
            and (not row["tmp_path"] or ap._lstat(row["tmp_path"]) is None) and ap._full_hash(final) == row["full_hash"]):
        src = c.cfg.locations[it["location"]].full_path(it["relpath"])
        _after_rename(c, it, src, "", final, row["full_hash"])  # records the copy; the move is redone below
        return _copy_row(c.con, c.pid, it["id"])
    if row["tmp_path"]:
        _remove_own_tmp(row["tmp_path"])
    _set_row(c, it, status="failed", message="interrupted copy discarded")
    return None


def _quarantine_filed(c: _Ctx, it, src: str, qdst: str, row, resumed: bool):
    """Second half of filing: the verified master copy exists; move the original to quarantine."""
    if not qdst:
        return "skipped", "recorded an interrupted copy", row["full_hash"]
    final, h = row["master_path"], row["full_hash"]
    bad = _verify_master_copy(row)
    if bad:
        return "skipped", f"{bad}; original left in place", h
    sst = ap._stat(src)
    if sst is None:
        dst_st = ap._lstat(qdst)
        if (dst_st is not None and stat_mod.S_ISREG(dst_st.st_mode) and dst_st.st_size == it["size"]
                and ap._full_hash(qdst) == h):
            return "moved", f"filed as {final}; found in quarantine (an earlier run stopped before recording it)", h
        return "skipped", f"source missing (the master copy {final} was kept)", h
    if sst.st_size != it["size"] or sst.st_mtime_ns != it["mtime_ns"]:
        return "skipped", f"source changed after it was copied; the master copy was kept: {final}", h
    # re-hash when resuming, or when the source's mtime is recent ("racy": a same-size write inside one timestamp
    # tick would leave size+mtime unchanged), so the original moved to quarantine is exactly the master copy
    racy = sst.st_mtime_ns >= time.time_ns() - ap.RACY_NS
    if (resumed or racy) and ap._full_hash(src) != h:
        return "skipped", f"source hash differs from its master copy; both kept: {final}", h
    mst = ap._stat(final)
    if mst is not None and ap._same_file(mst, sst):
        return "skipped", "master copy is the same file as the source", h
    if ap._lstat(qdst) is not None:
        return "skipped", f"quarantine destination exists; the master copy was kept: {final}", h
    if ap._sig(ap._stat(src)) != ap._sig(sst):
        return "skipped", f"source changed; the master copy was kept: {final}", h
    os.makedirs(long_path(os.path.dirname(qdst)), exist_ok=True)
    os.rename(long_path(src), long_path(qdst))
    return "moved", f"filed as {final}", h


def _dup_one(c: _Ctx, it) -> tuple[str, str, str | None]:
    """Quarantine another copy of content this plan filed; its kept copy is the new master file."""
    cfg = c.cfg
    loc, rel, g = it["location"], it["relpath"], it["group_hash"]
    if not cfg.is_media(it["kind"]):
        return "skipped", f"kind {it['kind']!r}: only photos/videos are filed", None
    role = cfg.role_of(loc, rel, it["kind"])
    if role != "target":
        return "skipped", f"location role is {role}: only target copies are quarantined", None
    if not _HEX64.match(g or ""):
        return "skipped", "plan item has no content hash", None
    src = cfg.locations[loc].full_path(rel)
    qdst = ap._quarantine_dst(src, c.pid, loc, rel)
    if ap._in_quarantine_tree(src):
        return "skipped", "source is inside a quarantine folder", None
    row = None if c.dry else _group_copy(c.con, c.pid, g)
    kept = row["master_path"] if row is not None else c.would.get(g)
    if kept is None:
        return "skipped", "its group's file was not filed (nothing to keep)", None
    sst = ap._stat(src)
    if sst is None:
        if not c.dry:
            dst_st = ap._lstat(qdst)
            if (dst_st is not None and stat_mod.S_ISREG(dst_st.st_mode) and dst_st.st_size == it["size"]
                    and ap._full_hash(qdst) == g):
                return "moved", f"identical copy of {kept}; found in quarantine (earlier run)", g
        return "skipped", "source missing", None
    if not stat_mod.S_ISREG(sst.st_mode):
        return "skipped", "source is not a regular file", None
    if sst.st_size != it["size"] or sst.st_mtime_ns != it["mtime_ns"]:
        return "skipped", "source changed since it was catalogued", None
    known = ap._valid_hash(it)
    if known is not None and known != g:
        return "skipped", "catalogue hash differs from the plan", None
    if ap._lstat(qdst) is not None:
        return "skipped", "quarantine destination exists", None
    if c.dry:
        return "would move", f"identical copy of {kept}", g
    bad = _verify_master_copy(row)
    if bad:
        return "skipped", f"{bad}; copy left in place", g
    mst = ap._stat(kept)
    if ap._same_file(mst, sst):
        return "skipped", "master copy is the same file as the source", g
    if ap._full_hash(src) != g:
        return "skipped", "source hash mismatch (modified since planning)", g
    if ap._sig(ap._stat(src)) != ap._sig(sst):
        return "skipped", "source changed during verify", g
    os.makedirs(long_path(os.path.dirname(qdst)), exist_ok=True)
    os.rename(long_path(src), long_path(qdst))
    return "moved", f"identical copy of {kept} (filed by this plan)", g


def apply_file_plan(cfg: Config, con: sqlite3.Connection, plan_id: str, dry_run: bool = False,
                    limit: int | None = None, cancel: threading.Event | None = None) -> None:
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise SystemExit(f"no such plan {plan_id}")
    if plan["status"] not in ("draft", "partial"):
        print(f"refusing: plan {plan_id} has status {plan['status']!r} (only 'draft' or 'partial' can be applied)")
        return
    mroot = cfg.media_master_root() if cfg.media_master else None
    if mroot is None or not _reachable(mroot):
        raise PlanError(f"the media master {mroot or '(not configured)'} is not reachable; nothing done")
    c = _Ctx(cfg, con, plan_id, dry_run)
    items = con.execute(
        "SELECT p.group_hash, p.role, f.*, fp.dest_relpath, fp.year FROM plan_items p JOIN files f ON f.id=p.file_id "
        "LEFT JOIN file_plan_items fp ON fp.plan_id=p.plan_id AND fp.file_id=p.file_id "
        "WHERE p.plan_id=? AND p.role IN ('file','dup_of_filed') AND NOT EXISTS (SELECT 1 FROM actions a "
        "WHERE a.plan_id=p.plan_id AND a.file_id=p.file_id AND a.status='moved') "
        "ORDER BY p.group_hash, CASE p.role WHEN 'file' THEN 0 ELSE 1 END, f.id", (plan_id,)).fetchall()
    moved = filed = skipped = failed = attempted = 0
    truncated = was_cancelled = False
    mf = manifest = None
    if not dry_run:
        pdir = ap.plan_dir(cfg, plan_id)
        pdir.mkdir(parents=True, exist_ok=True)
        mpath = pdir / "manifest.csv"
        new = not mpath.exists()
        mf = open(mpath, "a", newline="", encoding="utf-8")
        manifest = csv.writer(mf)
        if new:
            manifest.writerow(["src", "dst", "hash", "status", "message", "time"])

    def record(f, src, dst, h, status, msg):
        if dry_run:
            print(f"  [dry-run] {status}: {src}" + (f"  {msg}" if msg else ""))
            return
        now = time.time()
        con.execute("INSERT INTO actions(plan_id, file_id, src, dst, full_hash, status, message, at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (plan_id, f["id"], src, dst, h, status, msg, now))
        if status == "moved":
            con.execute("UPDATE files SET missing=1 WHERE id=?", (f["id"],))
            con.execute("UPDATE plans SET status='partial' WHERE id=? AND status='draft'", (plan_id,))
        con.commit()
        manifest.writerow([src, dst, h, status, msg, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))])
        mf.flush()

    try:
        for it in items:
            if limit is not None and attempted >= limit:
                truncated = True
                break
            if ap._cancelled(cancel):
                truncated = was_cancelled = True
                break
            attempted += 1
            loc, rel = it["location"], it["relpath"]
            if loc not in cfg.locations:
                skipped += 1
                record(it, f"{loc}:{rel}", "", None, "skipped", "location is disabled or unknown in the config")
                continue
            src = cfg.locations[loc].full_path(rel)
            dst = ap._quarantine_dst(src, plan_id, loc, rel)
            try:
                fn = _file_one if it["role"] == "file" else _dup_one
                status, msg, h = fn(c, it)
            except Exception as e:  # noqa: BLE001
                status, msg, h = "failed", f"{type(e).__name__}: {e}", None
            if status in ("moved", "would move", "would file"):
                moved += 1
                if it["role"] == "file":
                    filed += 1
            elif status == "failed":
                failed += 1
            else:
                skipped += 1
            record(it, src, dst, h, status, msg)
    finally:
        if mf:
            mf.close()
    if not dry_run:
        final = "partial" if (truncated or failed) else "applied"
        con.execute("UPDATE plans SET status=? WHERE id=?", (final, plan_id))
        con.commit()
    tag = "DRY RUN: " if dry_run else ""
    print(f"{tag}filing plan {plan_id}: {filed} {'would be filed' if dry_run else 'filed'}, "
          f"{moved - filed} identical copies {'would move' if dry_run else 'moved'} to quarantine, "
          f"{skipped} skipped, {failed} failed"
          + (", stopped at limit" if truncated and not was_cancelled else "")
          + (", cancelled (run apply again to resume)" if was_cancelled and not dry_run else "")
          + (", cancelled" if was_cancelled and dry_run else ""))


# ---------------------------------------------------------------------------------------------- restore / purge
def after_restore(cfg: Config, con: sqlite3.Connection, plan_id: str, a) -> str:
    """Called after an original was put back: remove the master copy this plan made for it, only if it is still
    exactly that copy and nothing else depends on it. Returns a message ('' if there was no copy)."""
    row = _copy_row(con, plan_id, a["file_id"])
    if row is None or row["status"] != "copied":
        return ""
    p = row["master_path"]

    def keep(why: str) -> str:
        con.execute("UPDATE file_copies SET message=?, at=? WHERE plan_id=? AND file_id=?",
                    (f"kept: {why}", time.time(), plan_id, a["file_id"]))
        con.commit()
        return f"master copy kept ({why}): {p}"

    if not p or not cfg.media_master or not cfg.in_media_master(cfg.media_master[0], row["master_relpath"] or ""):
        return keep("not a path inside the media master")
    if ap._in_quarantine_tree(p) or os.path.basename(p).startswith(TMP_PREFIX):
        return keep("unexpected path")
    st = ap._lstat(p)
    if st is None:
        con.execute("UPDATE file_copies SET status='removed', message='already gone', at=? WHERE plan_id=? AND file_id=?",
                    (time.time(), plan_id, a["file_id"]))
        if row["master_file_id"]:
            con.execute("UPDATE files SET missing=1 WHERE id=?", (row["master_file_id"],))
        con.commit()
        return f"master copy was already gone: {p}"
    if not stat_mod.S_ISREG(st.st_mode) or ap._is_link(st):
        return keep("not a regular file")
    if st.st_size != row["size"]:
        return keep("size changed")
    if ap._full_hash(p) != row["full_hash"]:
        return keep("content changed")
    mid = row["master_file_id"]
    if mid is not None:
        if con.execute("SELECT 1 FROM plan_items WHERE file_id=? LIMIT 1", (mid,)).fetchone() or \
                con.execute("SELECT 1 FROM actions WHERE file_id=? LIMIT 1", (mid,)).fetchone():
            return keep("another plan refers to it")
    if con.execute("SELECT 1 FROM actions a JOIN plan_items p ON p.plan_id=a.plan_id AND p.file_id=a.file_id "
                   "WHERE a.plan_id=? AND a.status='moved' AND p.group_hash=? AND a.file_id!=? LIMIT 1",
                   (plan_id, row["group_hash"], a["file_id"])).fetchone():
        return keep("other copies of it are still in quarantine")
    src_st = ap._stat(a["src"])
    if src_st is None or src_st.st_size != row["size"]:
        return keep("the restored original is not in place")
    if ap._same_file(src_st, st):
        return keep("same file as the original")
    if ap._full_hash(a["src"]) != row["full_hash"]:  # the master copy may be the only intact copy
        return keep("the restored original differs from it")
    if ap._sig(ap._lstat(p)) != ap._sig(st):
        return keep("changed while checking")
    os.remove(long_path(p))
    con.execute("UPDATE file_copies SET status='removed', message='removed by restore', at=? WHERE plan_id=? "
                "AND file_id=?", (time.time(), plan_id, a["file_id"]))
    if mid is not None:
        con.execute("UPDATE files SET missing=1 WHERE id=?", (mid,))
    con.commit()
    return f"master copy removed: {p}"


def purge_file_one(cfg: Config, con: sqlite3.Connection, a, plan_id: str) -> tuple[str, str]:
    """Empty quarantine for a filing plan: same path/link checks as for duplicates; the kept copy is the master
    copy this plan made for the group, which must still hold the content (size, and hash if its mtime changed)."""
    dst = a["dst"]
    if a["location"] not in cfg.locations:
        return "moved", "not purged: location is disabled or unknown in the config"
    if cfg.role_of(a["location"], a["relpath"], a["kind"]) != "target":
        return "moved", "not purged: file is not from a target location"
    g = a["group_hash"]
    if not g or a["full_hash"] is None or (_HEX64.match(g) and a["full_hash"] != g):
        return "moved", "not purged: action is not part of this plan's groups"
    row = _group_copy(con, plan_id, g)
    if row is None:
        return "moved", "not purged: no master copy recorded for this file"
    if row["full_hash"] != a["full_hash"]:
        return "moved", "not purged: master copy holds different content"
    if not _in_plan_quarantine_ok(dst, plan_id, a):
        return "moved", "not purged: path is not where apply put this file in this plan's _CO_Quarantine folder"
    if not ap._no_links_below_qroot(dst):
        return "moved", "not purged: a quarantine folder on the path is a link/junction (or missing)"
    bad = _verify_master_copy(row)
    if bad:
        return "moved", f"not purged: {bad}"
    if ap._in_quarantine_tree(row["master_path"]):
        return "moved", "not purged: master copy path is inside quarantine"
    dst_st = ap._lstat(dst)
    if dst_st is None:
        return "moved", "not purged: quarantined file missing"
    if not stat_mod.S_ISREG(dst_st.st_mode) or ap._is_link(dst_st):
        return "moved", "not purged: quarantined path is not a regular file"
    if dst_st.st_size != a["size"]:
        return "moved", "not purged: quarantined file size differs"
    if dst_st.st_mtime_ns != a["f_mtime"] and ap._full_hash(dst) != a["full_hash"]:
        return "moved", "not purged: quarantined file changed (hash differs from its master copy)"
    mst = ap._stat(row["master_path"])
    if mst is None or ap._same_file(mst, dst_st):
        return "moved", "not purged: quarantined file is the master copy itself"
    con.execute("UPDATE actions SET message=? WHERE id=?", (ap.PURGING, a["id"]))
    con.commit()
    os.remove(long_path(dst))
    return "purged", "deleted by Empty quarantine (filed into the master)"


def _in_plan_quarantine_ok(dst: str, plan_id: str, a) -> bool:
    return (ap._in_plan_quarantine(dst, plan_id)
            and dst.lower() == ap._quarantine_dst(a["src"], plan_id, a["location"], a["relpath"]).lower())
