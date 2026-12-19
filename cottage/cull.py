"""Cull plans (Phase M2): delete files the owner selected as junk, through the usual quarantine.

A cull plan has kind 'cull' (table plan_kind) and items with role 'cull' and no keeper. Selecting one file
selects every copy with the same full hash (identical content), on enabled locations whose role for that file
is target or media master (reference / protected copies are never added). `apply.apply_plan` moves the items
to _CO_Quarantine (recording each file's hash), undo/restore are unchanged, and `apply.purge_quarantine`
deletes them after the waiting period without a kept-copy check. This is the only way a media master file
can leave the master.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict

from .apply import CULL_ROLES, PlanError
from .config import Config
from .plan import _new_plan_id

CHUNK = 500


def _chunks(seq, n=CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _valid(r) -> str | None:
    h = r["full_hash"]
    return h if h and r["hashed_mtime_ns"] is not None and r["hashed_mtime_ns"] == r["mtime_ns"] else None


def collapse(cfg: Config, con: sqlite3.Connection, file_ids) -> dict:
    """Expand a selection with all identical copies. Read-only. Returns
    {'rows': {file_id: row}, 'selected': n, 'added': n, 'refused': n} (refused = not cullable)."""
    want = sorted({int(i) for i in file_ids})
    rows: dict[int, dict] = {}
    refused = 0
    hashes: set[str] = set()
    for ch in _chunks(want):
        for r in con.execute(f"SELECT * FROM files WHERE missing=0 AND id IN ({','.join('?' * len(ch))})", ch):
            r = dict(r)
            if cfg.role_of(r["location"], r["relpath"], r["kind"]) not in CULL_ROLES:
                refused += 1
                continue
            rows[r["id"]] = r
            h = _valid(r)
            if h:
                hashes.add(h)
    selected = len(rows)
    for ch in _chunks(sorted(hashes)):
        for r in con.execute(f"SELECT * FROM files WHERE missing=0 AND full_hash IN ({','.join('?' * len(ch))})", ch):
            if r["id"] in rows or _valid(r) is None:
                continue
            r = dict(r)
            if cfg.role_of(r["location"], r["relpath"], r["kind"]) in CULL_ROLES:
                rows[r["id"]] = r
    return {"rows": rows, "selected": selected, "added": len(rows) - selected, "refused": refused}


def preview(cfg: Config, con: sqlite3.Connection, file_ids) -> dict:
    """What a cull plan from this selection would hold: per location files/bytes, copies added, master files."""
    c = collapse(cfg, con, file_ids)
    by_loc: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    master = [0, 0]
    for r in c["rows"].values():
        a = by_loc[r["location"]]
        a[0] += 1
        a[1] += r["size"]
        if cfg.in_media_master(r["location"], r["relpath"]):
            master[0] += 1
            master[1] += r["size"]
    return {"files": len(c["rows"]), "bytes": sum(v[1] for v in by_loc.values()), "selected": c["selected"],
            "added": c["added"], "refused": c["refused"], "master_files": master[0], "master_bytes": master[1],
            "by_location": [{"location": k, "root": cfg.locations[k].root, "files": v[0], "bytes": v[1]}
                            for k, v in sorted(by_loc.items(), key=lambda kv: -kv[1][1])]}


def make_cull_plan(cfg: Config, con: sqlite3.Connection, file_ids, name: str | None = None,
                   clear_selection: bool = True) -> str:
    """Create a draft cull plan from the owner's selection (identical copies added). Returns the plan id."""
    c = collapse(cfg, con, file_ids)
    rows = c["rows"]
    if not rows:
        raise PlanError("nothing to delete: the selection holds no file that can be culled")
    pid = _new_plan_id(con)
    by_loc: dict[str, int] = defaultdict(int)
    by_kind: dict[str, int] = defaultdict(int)
    groups: set[str] = set()
    sel = {int(i) for i in file_ids}
    items = []
    for r in sorted(rows.values(), key=lambda r: (r["location"], r["relpath"].lower())):
        h = _valid(r) or f"id:{r['id']}"
        groups.add(h)
        why = "selected by the owner" if r["id"] in sel else "identical copy of a selected file"
        items.append((pid, h, r["id"], "cull", why))
        by_loc[r["location"]] += r["size"]
        by_kind[r["kind"]] += r["size"]
    total = sum(by_loc.values())
    scope = {"kind": "cull", "name": name, "groups": len(groups), "counts": {"cull": len(items)},
             "reclaimable_bytes": total, "reclaimable_by_location": dict(by_loc),
             "reclaimable_by_kind": dict(by_kind), "selected": c["selected"], "added_by_collapse": c["added"],
             "refused": c["refused"]}
    con.execute("INSERT INTO plans(id, created, scope_json, status) VALUES (?,?,?,'draft')",
                (pid, time.time(), json.dumps(scope)))
    con.execute("INSERT INTO plan_kind(plan_id, kind) VALUES (?, 'cull')", (pid,))
    con.executemany("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)", items)
    if clear_selection:
        con.executemany("DELETE FROM triage_selection WHERE file_id=?", [(i[2],) for i in items])
    con.commit()
    print(f"cull plan {pid}: {len(items):,} files ({c['added']:,} identical copies added), "
          f"{total / 1e9:.2f} GB to quarantine" + (f"; {c['refused']:,} selected files are not cullable "
                                                     "(reference/protected/disabled location)" if c["refused"] else ""))
    for loc, b in sorted(by_loc.items(), key=lambda x: -x[1]):
        print(f"  {loc}: {b / 1e9:.2f} GB")
    return pid
