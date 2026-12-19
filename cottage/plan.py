"""Duplicate planning: group files by full hash, choose keepers, store a draft plan."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import defaultdict

from .config import ABSENT, MEDIA_MASTER, Config

_COPY_RE = re.compile(r" - copy|\(copy\)|_copy|copy of | \(\d+\)", re.I)
_MEDIA_KINDS = ("image", "video")
# role of a non-keeper copy, by the copy's own role (only 'dup' is ever moved by a dedup plan)
ROLE_OF_COPY = {"target": "dup", "reference": "reference_dup", "protected": "protected_dup",
                MEDIA_MASTER: "master_dup"}
# A target copy whose folder also holds any of these is part of an app install, help system or saved web
# page: moving it would break that bundle, so it is reported as 'bundle_skip' and never quarantined.
DEFAULT_BUNDLE_EXTS = (
    ".exe", ".dll", ".sys", ".ocx", ".msi", ".jar", ".so", ".mui", ".chm", ".hlp",
    ".htm", ".html", ".xml", ".xaml", ".js", ".css", ".json", ".ini", ".cfg", ".qml", ".py",
)


def _new_plan_id(con: sqlite3.Connection) -> str:
    base = time.strftime("%Y%m%d-%H%M%S")
    pid, n = base, 1
    while con.execute("SELECT 1 FROM plans WHERE id=?", (pid,)).fetchone():
        n += 1
        pid = f"{base}-{n}"
    return pid


def _has_copy_marker(relpath: str) -> bool:
    return bool(_COPY_RE.search(relpath))


def _depth(relpath: str) -> int:
    return relpath.count("\\")


def _parent(relpath: str) -> str:
    return relpath.rsplit("\\", 1)[0] if "\\" in relpath else ""


def bundle_dirs(cfg: Config, con: sqlite3.Connection) -> set[tuple[str, str]]:
    """(location, folder) pairs on target locations whose folder holds an app/web file."""
    exts = [e.lower() for e in (getattr(cfg, "bundle_exts", None) or DEFAULT_BUNDLE_EXTS)]
    # with a [media] section photos/videos on every enabled location can be targets
    targets = [n for n, l in cfg.locations.items() if l.role == "target" or getattr(cfg, "media_kinds", ())]
    if not targets or not exts:
        return set()
    q = ("SELECT location, relpath FROM files WHERE missing=0 AND location IN (%s) AND ext IN (%s)"
         % (",".join("?" * len(targets)), ",".join("?" * len(exts))))
    out: set[tuple[str, str]] = set()
    for loc, rel in con.execute(q, targets + exts):
        out.add((loc, _parent(rel)))
        stem, ext = os.path.splitext(rel)
        if ext.lower() in (".htm", ".html", ".mht"):
            out.add((loc, stem + "_files"))  # saved web page: page.htm + page_files\
            out.add((loc, stem + ".files"))
    return out


def _sort_key(cfg: Config, row) -> tuple:
    rel = row["relpath"]
    return (_has_copy_marker(rel), not cfg.prefers_path(rel), _depth(rel),
            row["mtime_ns"], rel.lower())


def choose_keeper(cfg: Config, members: list) -> tuple[object, str]:
    """Return (keeper_row, keeper_reason). members are dicts with the file's role in '_role'."""
    by_role = defaultdict(list)
    for m in members:
        by_role[m["_role"]].append(m)
    masters = by_role.get(MEDIA_MASTER, [])
    if masters:  # photos/videos: a copy in the media master folder is always kept
        return min(masters, key=lambda r: _sort_key(cfg, r)), "media master"
    refs = by_role.get("reference", [])
    if refs:
        why = "reference"
        pool = refs
        if members[0]["kind"] in _MEDIA_KINDS and getattr(cfg, "media_master", None) is None:
            mref = [m for m in refs if cfg.locations[m["location"]].media_reference]
            if mref:
                pool, why = mref, "media master"
        return min(pool, key=lambda r: _sort_key(cfg, r)), why
    prot = by_role.get("protected", [])
    if prot:
        return min(prot, key=lambda r: _sort_key(cfg, r)), "protected"
    return min(by_role["target"], key=lambda r: _sort_key(cfg, r)), "best target"


def make_plan(cfg: Config, con: sqlite3.Connection, kinds: list[str] | None, name: str | None) -> str:
    kind_sql, params = "", []
    if kinds:
        kind_sql = " AND kind IN (%s)" % ",".join("?" * len(kinds))
        params = list(kinds)
    valid = "missing=0 AND full_hash IS NOT NULL AND hashed_mtime_ns = mtime_ns" + kind_sql
    hashes = [r[0] for r in con.execute(
        f"SELECT full_hash FROM files WHERE {valid} GROUP BY full_hash HAVING COUNT(*) > 1", params)]

    bundles = bundle_dirs(cfg, con)
    pid = _new_plan_id(con)
    con.execute("INSERT INTO plans(id, created, scope_json, status) VALUES (?,?,?,'draft')",
                (pid, time.time(), json.dumps({"kinds": kinds, "name": name}), ))
    n_groups = 0
    counts: dict[str, int] = defaultdict(int)
    reclaim_loc: dict[str, int] = defaultdict(int)
    reclaim_kind: dict[str, int] = defaultdict(int)
    reclaim_bytes = 0
    batch: list[tuple] = []

    for h in hashes:
        rows = [dict(r) for r in con.execute(f"SELECT * FROM files WHERE full_hash=? AND {valid}", [h] + params)]
        for r in rows:
            r["_role"] = cfg.role_of(r["location"], r["relpath"], r["kind"])
        rows = [r for r in rows if r["_role"] != ABSENT]  # disabled / unknown locations: treated as absent
        if len(rows) < 2:
            continue
        if not any(r["_role"] == "target" for r in rows):
            continue
        keeper, why = choose_keeper(cfg, rows)
        n_groups += 1
        kloc = keeper["location"]
        for r in rows:
            if r is keeper:
                role = "keep"
                reason = f"keeper: {why} copy in {kloc}"
            else:
                role = ROLE_OF_COPY[r["_role"]]
                reason = f"copy of keeper in {kloc} ({keeper['_role']})"
                if role == "dup" and ((r["location"], _parent(r["relpath"])) in bundles
                                      or cfg.in_bundle_path(r["relpath"])):
                    role = "bundle_skip"
                    reason += "; folder holds app/web files, left in place"
                if role == "dup":
                    reclaim_bytes += r["size"]
                    reclaim_loc[r["location"]] += r["size"]
                    reclaim_kind[r["kind"]] += r["size"]
            counts[role] += 1
            batch.append((pid, h, r["id"], role, reason))
        if len(batch) >= 5000:
            con.executemany("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)", batch)
            batch.clear()
    if batch:
        con.executemany("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)", batch)
    scope = {"kinds": kinds, "name": name, "groups": n_groups, "counts": dict(counts),
             "reclaimable_bytes": reclaim_bytes, "reclaimable_by_location": dict(reclaim_loc),
             "reclaimable_by_kind": dict(reclaim_kind)}
    con.execute("UPDATE plans SET scope_json=? WHERE id=?", (json.dumps(scope), pid))
    con.commit()

    print(f"plan {pid}: {n_groups} duplicate groups, {counts.get('dup', 0)} dup files to quarantine, "
          f"{reclaim_bytes / 1e9:.2f} GB reclaimable")
    for loc, b in sorted(reclaim_loc.items(), key=lambda x: -x[1]):
        print(f"  {loc}: {b / 1e9:.2f} GB")
    print(f"  report-only: {counts.get('reference_dup', 0)} reference_dup, {counts.get('protected_dup', 0)} protected_dup, "
          f"{counts.get('master_dup', 0)} master_dup, {counts.get('bundle_skip', 0)} bundle_skip")
    return pid
