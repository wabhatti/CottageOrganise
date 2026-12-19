"""Plan adjustments (draft plans only): skip a group, skip a folder, keep a different copy.

Overrides live in `plan_overrides`. The roles `cottage plan` produced are saved once in `plan_items_base`;
after every change the plan's effective roles are recomputed from base + overrides into `plan_items`
(new role `skipped`) and `plans.scope_json` totals are refreshed. `apply` only moves role `dup`, so it
honours the overrides without any change.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict

from .apply import PlanError
from .config import Config
from .db import plan_kind
from .plan import DEFAULT_BUNDLE_EXTS, ROLE_OF_COPY

OPS = ("skip_group", "skip_folder", "keep_file")
_ROLE_OF_LOC = ROLE_OF_COPY


def _plan(con: sqlite3.Connection, plan_id: str):
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise PlanError(f"no such plan {plan_id}")
    return plan


def check_adjustable(con: sqlite3.Connection, plan_id: str) -> None:
    """Refuse unless the plan is a draft without actions. Takes the write lock first (BEGIN IMMEDIATE) so no
    apply can start between this check and the adjustment's commit."""
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    try:
        _check(con, plan_id)
    except PlanError:
        con.rollback()
        raise


def _check(con: sqlite3.Connection, plan_id: str) -> None:
    plan = _plan(con, plan_id)
    if plan_kind(con, plan_id) != "dedup":
        raise PlanError(f"refusing: plan {plan_id} is a {plan_kind(con, plan_id)} plan; only duplicate plans can be adjusted")
    if plan["status"] != "draft":
        raise PlanError(f"refusing: plan {plan_id} has status {plan['status']!r}; only draft plans can be adjusted")
    if con.execute("SELECT 1 FROM actions WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone():
        raise PlanError(f"refusing: plan {plan_id} already has actions (it was applied); it cannot be adjusted")


def _ensure_base(con: sqlite3.Connection, plan_id: str) -> None:
    if not con.execute("SELECT 1 FROM plan_items_base WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone():
        con.execute("INSERT INTO plan_items_base(plan_id, group_hash, file_id, role, reason) "
                    "SELECT plan_id, group_hash, file_id, role, reason FROM plan_items WHERE plan_id=?", (plan_id,))


def _norm_folder(cfg: Config, location: str, folder: str) -> str:
    f = (folder or "").replace("/", "\\").strip()
    root = cfg.locations[location].root.rstrip("\\/")
    if f.lower() == root.lower():
        return ""
    if f.lower().startswith(root.lower() + "\\"):
        f = f[len(root) + 1:]
    return f.strip("\\")


def _in_folder(relpath: str, folder_low: str) -> bool:
    return folder_low == "" or relpath.lower().startswith(folder_low + "\\")


def _insert(con, plan_id, op, group_hash=None, location=None, folder=None, file_id=None, note=None) -> int:
    cur = con.execute("INSERT INTO plan_overrides(plan_id, op, group_hash, location, folder, file_id, note, created) "
                      "VALUES (?,?,?,?,?,?,?,?)", (plan_id, op, group_hash, location, folder, file_id, note, time.time()))
    return cur.lastrowid


def skip_group(cfg: Config, con: sqlite3.Connection, plan_id: str, group_hash: str, note: str | None = None) -> int:
    check_adjustable(con, plan_id)
    _ensure_base(con, plan_id)
    if not con.execute("SELECT 1 FROM plan_items_base WHERE plan_id=? AND group_hash=? LIMIT 1",
                       (plan_id, group_hash)).fetchone():
        con.rollback()
        raise PlanError(f"group {group_hash} is not in plan {plan_id}")
    if con.execute("SELECT 1 FROM plan_overrides WHERE plan_id=? AND op='skip_group' AND group_hash=?",
                   (plan_id, group_hash)).fetchone():
        con.rollback()
        raise PlanError("this group is already skipped")
    oid = _insert(con, plan_id, "skip_group", group_hash=group_hash, note=note)
    recompute(cfg, con, plan_id)
    print(f"adjustment #{oid}: skip group {group_hash[:12]}... in plan {plan_id}")
    return oid


def skip_folder(cfg: Config, con: sqlite3.Connection, plan_id: str, location: str, folder: str,
                note: str | None = None) -> int:
    check_adjustable(con, plan_id)
    if location not in cfg.locations:
        con.rollback()
        raise PlanError(f"unknown location {location!r}")
    f = _norm_folder(cfg, location, folder)
    if any(p in (".", "..") for p in f.split("\\")):
        con.rollback()
        raise PlanError("bad folder")
    _ensure_base(con, plan_id)
    fl = f.lower()
    rows = con.execute("SELECT f.relpath FROM plan_items_base b JOIN files f ON f.id=b.file_id "
                       "WHERE b.plan_id=? AND f.location=?", (plan_id, location)).fetchall()
    if not any(_in_folder(r["relpath"], fl) for r in rows):
        con.rollback()
        raise PlanError(f"no file of plan {plan_id} is in {location}\\{f}")
    for o in con.execute("SELECT folder FROM plan_overrides WHERE plan_id=? AND op='skip_folder' AND location=?",
                         (plan_id, location)):
        if (o["folder"] or "").lower() == fl:
            con.rollback()
            raise PlanError("this folder is already skipped")
    oid = _insert(con, plan_id, "skip_folder", location=location, folder=f, note=note)
    recompute(cfg, con, plan_id)
    print(f"adjustment #{oid}: skip folder {location}\\{f} (and below) in plan {plan_id}")
    return oid


def keep_file(cfg: Config, con: sqlite3.Connection, plan_id: str, file_id: int, note: str | None = None) -> int:
    check_adjustable(con, plan_id)
    _ensure_base(con, plan_id)
    b = con.execute("SELECT group_hash FROM plan_items_base WHERE plan_id=? AND file_id=?",
                    (plan_id, int(file_id))).fetchone()
    if b is None:
        con.rollback()
        raise PlanError(f"file {file_id} is not in plan {plan_id}")
    cur = con.execute("SELECT role FROM plan_items WHERE plan_id=? AND file_id=?", (plan_id, int(file_id))).fetchone()
    if cur is not None and cur["role"] == "keep":
        con.rollback()
        raise PlanError(f"file {file_id} is already the kept copy")
    f = con.execute("SELECT location FROM files WHERE id=?", (int(file_id),)).fetchone()
    if f is None or f["location"] not in cfg.locations:
        con.rollback()
        raise PlanError(f"file {file_id} is not in a configured location")
    # one keeper choice per group: the newest replaces an older one
    con.execute("DELETE FROM plan_overrides WHERE plan_id=? AND op='keep_file' AND group_hash=?",
                (plan_id, b["group_hash"]))
    oid = _insert(con, plan_id, "keep_file", group_hash=b["group_hash"], file_id=int(file_id), note=note)
    recompute(cfg, con, plan_id)
    print(f"adjustment #{oid}: keep file {file_id} in group {b['group_hash'][:12]}... of plan {plan_id}")
    return oid


def remove_override(cfg: Config, con: sqlite3.Connection, plan_id: str, override_id: int) -> None:
    check_adjustable(con, plan_id)
    cur = con.execute("DELETE FROM plan_overrides WHERE plan_id=? AND id=?", (plan_id, int(override_id)))
    if cur.rowcount == 0:
        con.rollback()
        raise PlanError(f"no adjustment #{override_id} in plan {plan_id}")
    _ensure_base(con, plan_id)
    recompute(cfg, con, plan_id)
    print(f"adjustment #{override_id} removed from plan {plan_id}")


def list_overrides(con: sqlite3.Connection, plan_id: str) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM plan_overrides WHERE plan_id=? ORDER BY id", (plan_id,))]


def describe(o: dict) -> str:
    if o["op"] == "skip_group":
        return f"skip group {o['group_hash']}"
    if o["op"] == "skip_folder":
        return f"skip folder {o['location']}\\{o['folder']} (and below)"
    if o["op"] == "keep_file":
        return f"keep file {o['file_id']} in group {o['group_hash']}"
    return o["op"]


# ---------------------------------------------------------------------------------------------- recompute
def _bundle_exts(cfg: Config) -> list[str]:
    return [e.lower() for e in (getattr(cfg, "bundle_exts", None) or DEFAULT_BUNDLE_EXTS)]


def _in_bundle(cfg: Config, con: sqlite3.Connection, location: str, relpath: str) -> bool:
    """Same rule as plan.bundle_dirs, for one file: its folder holds app/web files (or is a saved page's _files)."""
    if cfg.in_bundle_path(relpath):
        return True
    exts = _bundle_exts(cfg)
    if not exts:
        return False
    parent = relpath.rsplit("\\", 1)[0] if "\\" in relpath else ""
    ph = ",".join("?" * len(exts))
    if parent:
        q = (f"SELECT 1 FROM files WHERE location=? AND relpath>? AND relpath<? AND missing=0 AND ext IN ({ph}) "
             f"AND instr(substr(relpath, ?), '\\')=0 LIMIT 1")
        hit = con.execute(q, [location, parent + "\\", parent + "]"] + exts + [len(parent) + 2]).fetchone()
    else:
        q = f"SELECT 1 FROM files WHERE location=? AND missing=0 AND ext IN ({ph}) AND instr(relpath, '\\')=0 LIMIT 1"
        hit = con.execute(q, [location] + exts).fetchone()
    if hit:
        return True
    low = parent.lower()
    for suf in ("_files", ".files"):
        if low.endswith(suf):
            stem = parent[: -len(suf)]
            for ext in (".htm", ".html", ".mht"):
                if con.execute("SELECT 1 FROM files WHERE location=? AND relpath=? COLLATE NOCASE AND missing=0",
                               (location, stem + ext)).fetchone():
                    return True
    return False


def recompute(cfg: Config, con: sqlite3.Connection, plan_id: str) -> dict:
    """Rebuild plan_items (effective roles) and scope_json totals from plan_items_base + overrides. Commits."""
    ovs = list_overrides(con, plan_id)
    keep_ov: dict[str, dict] = {}
    skip_g: dict[str, dict] = {}
    skip_f: list[dict] = []
    for o in ovs:
        if o["op"] == "keep_file":
            keep_ov[o["group_hash"]] = o
        elif o["op"] == "skip_group":
            skip_g[o["group_hash"]] = o
        elif o["op"] == "skip_folder":
            skip_f.append(o)
    rows = con.execute(
        "SELECT b.group_hash, b.file_id, b.role, b.reason, f.location, f.relpath, f.size, f.kind "
        "FROM plan_items_base b JOIN files f ON f.id=b.file_id WHERE b.plan_id=?", (plan_id,)).fetchall()
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[r["group_hash"]].append(r)

    out: list[tuple] = []
    counts: dict[str, int] = defaultdict(int)
    reclaim_loc: dict[str, int] = defaultdict(int)
    reclaim_kind: dict[str, int] = defaultdict(int)
    reclaim = skipped_b = 0
    for h, members in groups.items():
        eff = {m["file_id"]: (m["role"], m["reason"]) for m in members}
        ko = keep_ov.get(h)
        if ko is not None and ko["file_id"] in eff:
            new = next(m for m in members if m["file_id"] == ko["file_id"])
            nloc = new["location"]
            for m in members:
                if m["file_id"] == new["file_id"]:
                    eff[m["file_id"]] = ("keep", f"keeper: chosen by adjustment #{ko['id']} (copy in {nloc})")
                    continue
                if m["role"] == "keep":
                    lrole = cfg.role_of(m["location"], m["relpath"], m["kind"])  # 'absent' -> reference_dup
                    role = _ROLE_OF_LOC.get(lrole, "reference_dup")
                    reason = f"copy of keeper in {nloc} (adjustment #{ko['id']}); was the planned keeper"
                    if role == "dup" and _in_bundle(cfg, con, m["location"], m["relpath"]):
                        role = "bundle_skip"
                        reason += "; folder holds app/web files, left in place"
                    eff[m["file_id"]] = (role, reason)
                else:
                    eff[m["file_id"]] = (m["role"], f"copy of keeper in {nloc} (adjustment #{ko['id']})"
                                         + ("; folder holds app/web files, left in place"
                                            if m["role"] == "bundle_skip" else ""))
        sg = skip_g.get(h)
        for m in members:
            role, reason = eff[m["file_id"]]
            if role == "dup":
                if sg is not None:
                    role, reason = "skipped", f"skipped by adjustment #{sg['id']} (group)"
                else:
                    for o in skip_f:
                        if o["location"] == m["location"] and _in_folder(m["relpath"], (o["folder"] or "").lower()):
                            role, reason = "skipped", f"skipped by adjustment #{o['id']} (folder {o['folder'] or '(root)'})"
                            break
            counts[role] += 1
            if role == "dup":
                reclaim += m["size"]
                reclaim_loc[m["location"]] += m["size"]
                reclaim_kind[m["kind"]] += m["size"]
            elif role == "skipped":
                skipped_b += m["size"]
            out.append((plan_id, h, m["file_id"], role, reason))

    con.execute("DELETE FROM plan_items WHERE plan_id=?", (plan_id,))
    con.executemany("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)", out)
    plan = con.execute("SELECT scope_json FROM plans WHERE id=?", (plan_id,)).fetchone()
    try:
        scope = json.loads(plan["scope_json"] or "{}")
    except ValueError:
        scope = {}
    scope.update({"groups": len(groups), "counts": dict(counts), "reclaimable_bytes": reclaim,
                  "reclaimable_by_location": dict(reclaim_loc), "reclaimable_by_kind": dict(reclaim_kind),
                  "overrides": len(ovs), "skipped_bytes": skipped_b})
    con.execute("UPDATE plans SET scope_json=? WHERE id=?", (json.dumps(scope), plan_id))
    con.commit()
    return scope
