"""Apply a plan (move dups to quarantine), undo / restore it, and empty its quarantine.

Nothing here deletes a user file except `purge_quarantine`, and that only deletes files a plan moved into
`<volume>\\_CO_Quarantine\\<plan_id>\\`, after the waiting period, after re-checking the kept copy.
"""
from __future__ import annotations

import csv
import os
import sqlite3
import stat as stat_mod
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import MEDIA_MASTER, Config, long_path
from .db import plan_kind

QDIR = "_CO_Quarantine"
MAX_WORKERS = 16  # same overall cap as hashing.py
# A hash computed ahead of the move is trusted (via size+mtime) only for files whose mtime is older than this
# before the hash started. Otherwise a same-size write inside the same timestamp tick (2 s on FAT, coarse on
# some SMB servers, or a server clock running behind) could leave size+mtime unchanged ("racy" stat).
RACY_NS = 3600 * 10**9
PURGING = "purge in progress"  # actions.message while a file is being deleted (crash recovery marker)
# Roles a cull plan (the owner chose to delete these files) may move: never reference or protected files.
# A media master file can leave the master only this way.
CULL_ROLES = ("target", MEDIA_MASTER)


def _in_quarantine_tree(path: str) -> bool:
    return ("\\" + QDIR.lower() + "\\") in path.lower()


def _same_file(a, b) -> bool:
    """Two stats name the same physical file (aliased roots, junctions, hard links)."""
    return bool(a.st_ino) and bool(a.st_dev) and (a.st_ino, a.st_dev) == (b.st_ino, b.st_dev)


class PlanError(Exception):
    """A refused plan operation (bad state, bad arguments). Nothing was changed."""


def _full_hash(path: str) -> str:
    from .hashing import full_hash
    return full_hash(path)


def _volume_root(full_path: str) -> str:
    """Drive root ('C:') or UNC share root ('\\\\host\\share') of a path, without trailing slash."""
    return os.path.splitdrive(full_path)[0]


def plan_dir(cfg: Config, plan_id: str) -> Path:
    return Path(cfg.db_path).parent / "plans" / plan_id


def _quarantine_dst(src: str, plan_id: str, loc: str, relpath: str) -> str:
    return f"{_volume_root(src)}\\{QDIR}\\{plan_id}\\{loc}\\{relpath}"


def _cancelled(cancel: threading.Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def _sig(st) -> tuple[int, int] | None:
    return (st.st_size, st.st_mtime_ns) if st is not None else None


# ---------------------------------------------------------------------------------------------- verify
class _Verifier:
    """Re-hashes sources (and changed keepers) ahead of the apply loop in per-location thread pools.

    Results are only *hints*: each carries the (size, mtime) the file had before and after hashing. The main
    loop uses a hint only if the file's stat, taken by the main loop right before the move, still equals it;
    otherwise it hashes again itself. Moves and DB writes stay in the main thread, in item order.
    """

    def __init__(self, cfg: Config, n_locations: int):
        self.cfg = cfg
        self.w = max(1, min(cfg.threads_per_root, MAX_WORKERS // max(1, n_locations)))
        self.pools: dict[str, ThreadPoolExecutor] = {}
        self._klock = threading.Lock()
        self._kmemo: dict[str, dict] = {}

    def submit(self, loc: str, fn, *args):
        pool = self.pools.get(loc)
        if pool is None:
            pool = self.pools[loc] = ThreadPoolExecutor(max_workers=self.w, thread_name_prefix=f"verify-{loc}")
        return pool.submit(fn, *args)

    def close(self) -> None:
        for p in self.pools.values():
            p.shutdown(wait=True, cancel_futures=True)

    # -- worker side
    def prefetch_cull(self, src: str, size: int) -> tuple | None:
        """Cull plans have no keeper: just (src_hash, src_sig) or None."""
        return self._hash_src(src, size)

    def prefetch(self, src: str, size: int, keeper) -> tuple | None:
        """(src_hash, src_sig) or None when the cheap checks already fail (the main loop then reports why)."""
        if keeper is None or keeper["location"] not in self.cfg.locations:
            return None
        kpath = self.cfg.locations[keeper["location"]].full_path(keeper["relpath"])
        kst = _stat(kpath)
        if kst is None or kst.st_size != keeper["size"]:
            return None
        if kst.st_mtime_ns != keeper["mtime_ns"]:
            self.keeper_hash(kpath, kst)
        return self._hash_src(src, size)

    def _hash_src(self, src: str, size: int) -> tuple | None:
        t0 = time.time_ns()
        s1 = _stat(src)
        if s1 is None or s1.st_size != size:
            return None
        h = _full_hash(src)
        s2 = _stat(src)
        ok = _sig(s1) == _sig(s2) and s1.st_mtime_ns < t0 - RACY_NS
        return h, (_sig(s1) if ok else None)

    def keeper_hash(self, kpath: str, kst) -> str:
        """Hash of a keeper whose mtime changed; computed once per (path, size, mtime)."""
        with self._klock:
            ent = self._kmemo.setdefault(kpath.lower(), {"lock": threading.Lock(), "val": None})
        with ent["lock"]:
            if ent["val"] is not None and ent["val"][1] == _sig(kst):
                return ent["val"][0]
            t0 = time.time_ns()
            s1 = _stat(kpath)
            h = _full_hash(kpath)
            s2 = _stat(kpath)
            if _sig(s1) == _sig(s2) == _sig(kst):
                if kst.st_mtime_ns < t0 - RACY_NS:  # only a non-racy signature may be reused later
                    ent["val"] = (h, _sig(kst))
            else:  # changed while hashing: report as changed (never matches a real hash)
                h = "changed-while-hashing"
            return h


def apply_plan(cfg: Config, con: sqlite3.Connection, plan_id: str, dry_run: bool = False,
               limit: int | None = None, cancel: threading.Event | None = None) -> None:
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise SystemExit(f"no such plan {plan_id}")
    if plan["status"] not in ("draft", "partial"):
        print(f"refusing: plan {plan_id} has status {plan['status']!r} (only 'draft' or 'partial' can be applied)")
        return
    pkind = plan_kind(con, plan_id)
    if pkind == "file":  # filing plans (Phase M3): copy into the master, verify, then quarantine the original
        from .filing import apply_file_plan
        apply_file_plan(cfg, con, plan_id, dry_run=dry_run, limit=limit, cancel=cancel)
        return
    if pkind not in ("dedup", "cull"):
        raise PlanError(f"plan {plan_id} is a {pkind!r} plan; apply_plan handles dedup and cull plans only")
    cull = pkind == "cull"
    # A 'partial' plan resumes: items already moved (and not restored) are not attempted again.
    items = con.execute(
        "SELECT p.group_hash, f.* FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? AND p.role=? AND NOT EXISTS (SELECT 1 FROM actions a "
        "WHERE a.plan_id=p.plan_id AND a.file_id=p.file_id AND a.status='moved') ORDER BY f.id",
        (plan_id, "cull" if cull else "dup")).fetchall()
    keepers = {r["group_hash"]: r for r in con.execute(
        "SELECT p.group_hash, f.* FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? AND p.role='keep'", (plan_id,))}
    moved = skipped = failed = 0
    attempted = 0
    truncated = False
    was_cancelled = False
    manifest = None
    mf = None
    if not dry_run:
        pdir = plan_dir(cfg, plan_id)
        pdir.mkdir(parents=True, exist_ok=True)
        mpath = pdir / "manifest.csv"
        new = not mpath.exists()
        mf = open(mpath, "a", newline="", encoding="utf-8")
        manifest = csv.writer(mf)
        if new:
            manifest.writerow(["src", "dst", "hash", "status", "message", "time"])

    def record(f, src, dst, h, status, msg):
        if dry_run:
            print(f"  [dry-run] {status}: {src} -> {dst}" + (f"  ({msg})" if msg else ""))
            return
        now = time.time()
        con.execute("INSERT INTO actions(plan_id, file_id, src, dst, full_hash, status, message, at) "
                    "VALUES (?,?,?,?,?,?,?,?)", (plan_id, f["id"], src, dst, h, status, msg, now))
        if status == "moved":
            con.execute("UPDATE files SET missing=1 WHERE id=?", (f["id"],))
            # in the same commit: a run that stops before the end leaves a 'partial' plan (undo/restore work)
            con.execute("UPDATE plans SET status='partial' WHERE id=? AND status='draft'", (plan_id,))
        con.commit()
        manifest.writerow([src, dst, h, status, msg, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))])
        mf.flush()

    todo = items if limit is None else items[:max(0, limit)]
    ver = _Verifier(cfg, len({it["location"] for it in todo}) or 1)
    ahead = max(8, ver.w * 4)
    futs: dict[int, object] = {}
    nxt = 0

    def fill(upto: int) -> None:
        nonlocal nxt
        while nxt < min(upto, len(todo)):
            it = todo[nxt]
            role_ = cfg.role_of(it["location"], it["relpath"], it["kind"])
            if role_ in (CULL_ROLES if cull else ("target",)):
                src_ = cfg.locations[it["location"]].full_path(it["relpath"])
                if cull:
                    futs[nxt] = ver.submit(it["location"], ver.prefetch_cull, src_, it["size"])
                else:
                    futs[nxt] = ver.submit(it["location"], ver.prefetch, src_, it["size"],
                                           keepers.get(it["group_hash"]))
            nxt += 1

    def src_hash(i: int, src: str, sst) -> str:
        fut = futs.pop(i, None)
        res = None
        if fut is not None:
            try:
                res = fut.result()
            except Exception:  # noqa: BLE001 - recomputed below, which raises the real error
                res = None
        if res is not None and res[1] is not None and res[1] == _sig(sst):
            return res[0]
        return _full_hash(src)

    try:
        for i, it in enumerate(items):
            if limit is not None and attempted >= limit:
                truncated = True
                break
            if _cancelled(cancel):
                truncated = was_cancelled = True
                break
            fill(i + ahead)
            attempted += 1
            loc, rel = it["location"], it["relpath"]
            if loc not in cfg.locations:
                skipped += 1
                record(it, f"{loc}:{rel}", "", None, "skipped", "location is disabled or unknown in the config")
                continue
            src = cfg.locations[loc].full_path(rel)
            dst = _quarantine_dst(src, plan_id, loc, rel)
            h = it["group_hash"]
            status, msg = "skipped", ""
            if cull:
                try:
                    status, msg, h = _cull_one(cfg, it, src, dst, dry_run, lambda s_: src_hash(i, src, s_))
                except Exception as e:  # noqa: BLE001
                    status, msg, h = "failed", f"{type(e).__name__}: {e}", None
                finally:
                    futs.pop(i, None)
                if status in ("moved", "would move"):
                    moved += 1
                elif status == "failed":
                    failed += 1
                else:
                    skipped += 1
                record(it, src, dst, h, status, msg)
                continue
            try:
                if cfg.role_of(loc, rel, it["kind"]) != "target":
                    msg = "location is not a target"
                elif _in_quarantine_tree(src):
                    msg = "source is inside a quarantine folder"
                elif _stat(src) is None and _lstat(dst) is not None:
                    # an earlier run moved it but stopped before recording the move: record it now
                    dst_st = _lstat(dst)
                    if (stat_mod.S_ISREG(dst_st.st_mode) and dst_st.st_size == it["size"]
                            and _full_hash(dst) == h):
                        if dry_run:
                            msg = "already in quarantine from an interrupted run (apply will record it)"
                        else:
                            status, msg = "moved", "found in quarantine: an earlier run stopped before recording it"
                    else:
                        msg = "source missing; a different file is at the quarantine path"
                else:
                    keeper = keepers.get(h)
                    if keeper is None:
                        msg = "no keeper in plan"
                    elif keeper["location"] not in cfg.locations:
                        msg = "keeper's location is disabled or unknown in the config"
                    else:
                        kpath = cfg.locations[keeper["location"]].full_path(keeper["relpath"])
                        kst = _stat(kpath)
                        sst = _stat(src)
                        if kpath.lower() == src.lower():
                            msg = "keeper is same file"
                        elif _in_quarantine_tree(kpath):
                            msg = "keeper is inside a quarantine folder"
                        elif kst is None:
                            msg = "keeper missing"
                        elif kst.st_size != keeper["size"]:
                            msg = "keeper size changed"
                        elif sst is None:
                            msg = "source missing"
                        elif _same_file(kst, sst):
                            msg = "keeper is same file (same file id: aliased path or hard link)"
                        elif sst.st_size != it["size"]:
                            msg = "source size changed"
                        elif keeper["full_hash"] != h or it["full_hash"] != h:
                            msg = "recorded hash differs from plan group hash"
                        elif src_hash(i, src, sst) != h:
                            msg = "source hash mismatch (modified since planning)"
                        elif kst.st_mtime_ns != keeper["mtime_ns"] and ver.keeper_hash(kpath, kst) != h:
                            msg = "keeper hash mismatch"
                        elif os.path.exists(long_path(dst)):
                            msg = "destination exists"
                        elif _sig(_stat(src)) != _sig(sst):
                            msg = "source changed during verify"
                        elif dry_run:
                            status = "would move"
                        else:
                            os.makedirs(long_path(os.path.dirname(dst)), exist_ok=True)
                            os.rename(long_path(src), long_path(dst))
                            status = "moved"
            except Exception as e:  # noqa: BLE001
                status, msg = "failed", f"{type(e).__name__}: {e}"
            finally:
                futs.pop(i, None)
            if status in ("moved", "would move"):
                moved += 1
            elif status == "failed":
                failed += 1
            else:
                skipped += 1
            record(it, src, dst, h, status, msg)
    finally:
        ver.close()
        if mf:
            mf.close()

    if not dry_run:
        final = "partial" if (truncated or failed) else "applied"
        con.execute("UPDATE plans SET status=? WHERE id=?", (final, plan_id))
        con.commit()
    tag = "DRY RUN: " if dry_run else ""
    print(f"{tag}plan {plan_id}: {moved} {'would move' if dry_run else 'moved'}, "
          f"{skipped} skipped, {failed} failed" + (", stopped at limit" if truncated and not was_cancelled else "")
          + (", cancelled (run apply again to resume)" if was_cancelled and not dry_run else "")
          + (", cancelled" if was_cancelled and dry_run else ""))


def _valid_hash(f) -> str | None:
    """The catalogue's full hash of a file row, if it is still valid for the recorded mtime."""
    if f["full_hash"] and f["hashed_mtime_ns"] is not None and f["hashed_mtime_ns"] == f["mtime_ns"]:
        return f["full_hash"]
    return None


def _cull_one(cfg: Config, it, src: str, dst: str, dry_run: bool, hash_src) -> tuple[str, str, str | None]:
    """Move one file the owner chose to delete (cull plan) to quarantine. Returns (status, message, hash).

    No keeper: the checks are that the file is a target or media-master file, unchanged since it was
    catalogued (size + mtime, and the catalogue hash if one is recorded), and that its hash is recorded."""
    role = cfg.role_of(it["location"], it["relpath"], it["kind"])
    known = _valid_hash(it)
    if not cfg.is_media(it["kind"]):
        return "skipped", f"kind {it['kind']!r}: only photos/videos can be culled", None
    if role not in CULL_ROLES:
        return "skipped", f"location role is {role}: only target or media-master files can be culled", None
    # The plan's group: the content the owner saw (full hash) or, for a file that had no valid hash, its
    # id/size/mtime when the plan was made. A file changed since then (even if rescanned) is not culled.
    g = it["group_hash"] or ""
    want = None
    if g.startswith("id:"):
        if g != f"id:{it['id']}:{it['size']}:{it['mtime_ns']}":
            return "skipped", "file changed since the plan was made (select it again)", None
    elif g:
        want = g
        if known is not None and known != want:
            return "skipped", "file changed since the plan was made (catalogue hash differs)", None
    else:
        return "skipped", "plan item has no group", None
    if _in_quarantine_tree(src):
        return "skipped", "source is inside a quarantine folder", None
    sst = _stat(src)
    if sst is None:
        dst_st = _lstat(dst)
        if dst_st is None:
            return "skipped", "source missing", None
        # an earlier run moved it but stopped before recording the move (rename keeps size and mtime)
        if (stat_mod.S_ISREG(dst_st.st_mode) and dst_st.st_size == it["size"]
                and dst_st.st_mtime_ns == it["mtime_ns"]):
            h = _full_hash(dst)
            if (known is None or h == known) and (want is None or h == want):
                if dry_run:
                    return "skipped", "already in quarantine from an interrupted run (apply will record it)", h
                return "moved", "found in quarantine: an earlier run stopped before recording it", h
        return "skipped", "source missing; a different file is at the quarantine path", None
    if not stat_mod.S_ISREG(sst.st_mode):
        return "skipped", "source is not a regular file", None
    if sst.st_size != it["size"] or sst.st_mtime_ns != it["mtime_ns"]:
        return "skipped", "source changed since it was catalogued (rescan, then select it again)", None
    h = hash_src(sst)
    if known is not None and h != known:
        return "skipped", "source hash differs from the catalogue (modified since hashing)", None
    if want is not None and h != want:
        return "skipped", "source hash differs from the plan (not the content that was selected)", None
    if os.path.exists(long_path(dst)):
        return "skipped", "destination exists", h
    if _sig(_stat(src)) != _sig(sst):
        return "skipped", "source changed during verify", h
    if dry_run:
        return "would move", "", h
    os.makedirs(long_path(os.path.dirname(dst)), exist_ok=True)
    os.rename(long_path(src), long_path(dst))
    return "moved", "", h


def _stat(path: str):
    try:
        return os.stat(long_path(path))
    except OSError:
        return None


def _prune_quarantine(dst: str) -> None:
    """Remove now-empty dirs from dst's parent up to and including _CO_Quarantine."""
    marker = "\\" + QDIR + "\\"
    i = dst.find(marker)
    if i < 0:
        return
    qroot = dst[: i + len(marker) - 1]
    d = os.path.dirname(dst)
    while len(d) > len(qroot):
        try:
            os.rmdir(long_path(d))
        except OSError:
            return
        d = os.path.dirname(d)
    try:
        os.rmdir(long_path(qroot))
    except OSError:
        pass


# ---------------------------------------------------------------------------------------------- undo / restore
def _restore_rows(con: sqlite3.Connection, acts: list, how: str,
                  cancel: threading.Event | None, after=None) -> tuple[int, int, int, bool]:
    """Move quarantined files back (same checks for undo and restore). Returns (restored, skipped, failed, cancelled).
    after(action): called once a file is back (filing plans remove the master copy they made there)."""
    restored = skipped = failed = 0
    for a in acts:
        if _cancelled(cancel):
            print("  cancelled: the remaining files stay in quarantine")
            return restored, skipped, failed, True
        src, dst = a["src"], a["dst"]
        try:
            if not os.path.exists(long_path(dst)):
                skipped += 1
                print(f"  skip (quarantined file missing): {dst}")
            elif os.path.exists(long_path(src)):
                skipped += 1
                print(f"  skip (original location occupied): {src}")
            else:
                os.makedirs(long_path(os.path.dirname(src)), exist_ok=True)
                os.rename(long_path(dst), long_path(src))
                con.execute("UPDATE actions SET status='restored', message=?, at=? WHERE id=?",
                            (how, time.time(), a["id"]))
                con.execute("UPDATE files SET missing=0 WHERE id=?", (a["file_id"],))
                con.commit()
                restored += 1
                _prune_quarantine(dst)
                if after is not None:
                    note = after(a)
                    if note:
                        print(f"  {note}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  failed: {src}: {e}")
    return restored, skipped, failed, False


def _finish_restore(con: sqlite3.Connection, plan_id: str) -> int:
    left = con.execute("SELECT COUNT(*) FROM actions WHERE plan_id=? AND status='moved'", (plan_id,)).fetchone()[0]
    con.execute("UPDATE plans SET status=? WHERE id=?", ("partial" if left else "undone", plan_id))
    con.commit()
    return left


def undo_plan(cfg: Config, con: sqlite3.Connection, plan_id: str, cancel: threading.Event | None = None) -> None:
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise SystemExit(f"no such plan {plan_id}")
    if plan["status"] == "draft" and not _has_moved(con, plan_id):
        print(f"plan {plan_id} was never applied; nothing to undo")
        return
    acts = con.execute("SELECT * FROM actions WHERE plan_id=? AND status='moved' ORDER BY id", (plan_id,)).fetchall()
    after = _file_after(cfg, con, plan_id)
    if after is not None:  # filing plans: identical copies first, so each master copy is free to go last
        acts = acts[::-1]
    restored, skipped, failed, _ = _restore_rows(con, acts, "restored by undo", cancel, after)
    left = _finish_restore(con, plan_id)
    print(f"undo {plan_id}: {restored} restored, {skipped} skipped, {failed} failed, {left} still quarantined")


def _file_after(cfg: Config, con: sqlite3.Connection, plan_id: str):
    """Restore hook for filing plans (None for other plans)."""
    if plan_kind(con, plan_id) != "file":
        return None
    from .filing import after_restore
    return lambda a: after_restore(cfg, con, plan_id, a)


def _has_moved(con: sqlite3.Connection, plan_id: str) -> bool:
    """A 'draft' plan can hold moved files only if an older version's apply stopped before its end."""
    return con.execute("SELECT 1 FROM actions WHERE plan_id=? AND status='moved' LIMIT 1",
                       (plan_id,)).fetchone() is not None


def _under(path: str, folder: str) -> bool:
    p, f = path.lower(), folder.lower().rstrip("\\")
    return p.startswith(f + "\\")


def restore_actions(cfg: Config, con: sqlite3.Connection, plan_id: str, action_ids: list[int] | None = None,
                    folder_prefix: str | list[str] | None = None,
                    cancel: threading.Event | None = None) -> dict:
    """Restore a subset of a plan's quarantined files: by action id and/or by original folder (and below).

    Same checks as `undo_plan`. Plan status becomes 'partial' if any file stays quarantined, else 'undone'.
    """
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise PlanError(f"no such plan {plan_id}")
    if plan["status"] == "draft" and not _has_moved(con, plan_id):
        raise PlanError(f"plan {plan_id} was never applied; nothing to restore")
    folders = [folder_prefix] if isinstance(folder_prefix, str) else list(folder_prefix or [])
    folders = [f.strip().rstrip("\\") for f in folders]
    if any(len(f) < 3 for f in folders):
        raise PlanError("folder must be a full original folder path (use undo to restore everything)")
    ids = {int(i) for i in (action_ids or [])}
    if not ids and not folders:
        raise PlanError("nothing selected: give action ids or a folder")
    acts = [a for a in con.execute("SELECT * FROM actions WHERE plan_id=? AND status='moved' ORDER BY id",
                                   (plan_id,))
            if a["id"] in ids or any(_under(a["src"], f) for f in folders)]
    unknown = ids - {a["id"] for a in acts}
    if unknown:
        print(f"  not quarantined by this plan (ignored): {', '.join(map(str, sorted(unknown)))}")
    after = _file_after(cfg, con, plan_id)
    if after is not None:
        acts = acts[::-1]
    restored, skipped, failed, was_cancelled = _restore_rows(con, acts, "restored (selected)", cancel, after)
    left = _finish_restore(con, plan_id)
    print(f"restore {plan_id}: {restored} restored, {skipped} skipped, {failed} failed, {left} still quarantined"
          + (", cancelled" if was_cancelled else ""))
    return {"selected": len(acts), "restored": restored, "skipped": skipped, "failed": failed, "left": left}


# ---------------------------------------------------------------------------------------------- empty quarantine
def _qvol(dst: str) -> str:
    """The volume part of a quarantine path (everything before \\_CO_Quarantine\\)."""
    i = dst.lower().find("\\" + QDIR.lower() + "\\")
    return dst[:i] if i >= 0 else _volume_root(dst)


def _in_plan_quarantine(dst: str, plan_id: str) -> bool:
    """True only for a path strictly inside <volume>\\_CO_Quarantine\\<plan_id>\\ with no '.'/'..' parts."""
    # '/' is a separator too and '\\?\' paths skip normalisation: either could hide a '..' from the checks below
    if "/" in dst or dst.startswith(("\\\\?\\", "\\\\.\\")) or os.path.normpath(dst) != dst:
        return False
    marker = f"\\{QDIR}\\{plan_id}\\".lower()
    low = dst.lower()
    i = low.find(marker)
    if i < 0 or low.count("\\" + QDIR.lower() + "\\") != 1:
        return False
    rest = dst[i + len(marker):]
    parts = rest.split("\\")
    if not rest or any(p in ("", ".", "..") for p in parts):
        return False
    return not any(p in (".", "..") for p in dst[:i].split("\\"))


def _is_link(st) -> bool:
    return stat_mod.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)  # REPARSE_POINT


def _no_links_below_qroot(dst: str) -> bool:
    """True if <volume>\\_CO_Quarantine and every folder below it on the way to dst are real directories (no
    junction / symlink / other reparse point that could redirect the delete to a file outside quarantine)."""
    i = dst.lower().find("\\" + QDIR.lower() + "\\")
    if i < 0:
        return False
    p = dst[: i + len(QDIR) + 1]
    for part in [""] + dst[i + len(QDIR) + 2:].split("\\")[:-1]:
        if part:
            p = p + "\\" + part
        st = _lstat(p)
        if st is None or _is_link(st) or not stat_mod.S_ISDIR(st.st_mode):
            return False
    return True


def purge_eligibility(cfg: Config, con: sqlite3.Connection, plan_id: str, location: str | None = None,
                      min_age_days: float | None = None) -> dict:
    """Read-only: what Empty quarantine would cover, and from when it is allowed."""
    days = cfg.quarantine_days if min_age_days is None else min_age_days
    q = ("SELECT COUNT(*) n, COALESCE(SUM(f.size),0) b, MAX(a.at) newest FROM actions a "
         "LEFT JOIN files f ON f.id=a.file_id WHERE a.plan_id=? AND a.status='moved'")
    args: list = [plan_id]
    if location:
        q += " AND f.location=?"
        args.append(location)
    r = con.execute(q, args).fetchone()
    ready_at = (r["newest"] + days * 86400) if r["newest"] else None
    return {"files": r["n"], "bytes": r["b"], "ready_at": ready_at, "days": days,
            "ready": bool(r["n"]) and ready_at is not None and time.time() >= ready_at}


def purge_quarantine(cfg: Config, con: sqlite3.Connection, plan_id: str, location: str | None = None,
                     confirm: str | None = None, min_age_days: float | None = None,
                     cancel: threading.Event | None = None) -> dict:
    """Empty quarantine (permanent): delete files a plan moved to _CO_Quarantine, after all safety checks."""
    if confirm is None or str(confirm).strip() != plan_id:
        raise PlanError(f"refusing: confirm must be the plan id {plan_id!r}")
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise PlanError(f"no such plan {plan_id}")
    if plan["status"] not in ("applied", "partial"):
        raise PlanError(f"refusing: plan {plan_id} has status {plan['status']!r} (only applied/partial)")
    if location is not None and location not in cfg.locations:
        raise PlanError(f"unknown location {location!r}")
    days = cfg.quarantine_days if min_age_days is None else float(min_age_days)
    if days < 0:
        raise PlanError("min_age_days must be >= 0")
    pk = plan_kind(con, plan_id)
    cull = pk == "cull"
    q = ("SELECT a.*, f.location, f.relpath, f.size, f.kind, f.mtime_ns AS f_mtime, pi.group_hash "
         "FROM actions a JOIN files f ON f.id=a.file_id "
         "LEFT JOIN plan_items pi ON pi.plan_id=a.plan_id AND pi.file_id=a.file_id "
         "WHERE a.plan_id=? AND a.status='moved'")
    args: list = [plan_id]
    if location:
        q += " AND f.location=?"
        args.append(location)
    acts = con.execute(q + " ORDER BY a.id", args).fetchall()
    if not acts:
        print(f"purge {plan_id}: nothing in quarantine" + (f" for {location}" if location else ""))
        return {"purged": 0, "failed": 0, "freed": {}}
    now = time.time()
    newest = max(a["at"] for a in acts)
    if now - newest < days * 86400:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(newest + days * 86400))
        raise PlanError(f"refusing: quarantine is younger than {days:g} days; Empty is available on {when}")
    keepers = {r["group_hash"]: r for r in con.execute(
        "SELECT p.group_hash, f.* FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? AND p.role='keep'", (plan_id,))}

    pdir = plan_dir(cfg, plan_id)
    pdir.mkdir(parents=True, exist_ok=True)
    cpath = pdir / "purge.csv"
    new = not cpath.exists()
    purged = failed = 0
    freed: dict[str, int] = {}
    khash: dict[str, str] = {}
    was_cancelled = False
    with open(cpath, "a", newline="", encoding="utf-8") as fh:
        out = csv.writer(fh)
        if new:
            out.writerow(["action_id", "src", "dst", "size", "status", "message", "time"])
        for a in acts:
            if _cancelled(cancel):
                was_cancelled = True
                break
            dst, h = a["dst"], a["group_hash"]
            status, msg = "moved", ""
            try:
                keeper = keepers.get(h) if h else None
                if a["message"] == PURGING and _lstat(dst) is None:
                    # an earlier run deleted it (all checks passed) but stopped before recording that
                    status, msg = "purged", "deleted by Empty quarantine (recorded after an interrupted run)"
                elif cull:
                    status, msg = _purge_cull_one(cfg, con, a, plan_id)
                elif pk == "file":
                    from .filing import purge_file_one
                    status, msg = purge_file_one(cfg, con, a, plan_id)
                elif a["location"] not in cfg.locations or cfg.role_of(a["location"], a["relpath"], a["kind"]) != "target":
                    msg = "not purged: file is not from a target location"
                elif h is None or a["full_hash"] != h:
                    msg = "not purged: action is not part of this plan's groups"
                elif keeper is None or keeper["location"] not in cfg.locations:
                    msg = "not purged: plan has no kept copy for this group"
                elif not _in_plan_quarantine(dst, plan_id):
                    msg = "not purged: path is not inside this plan's _CO_Quarantine folder"
                elif dst.lower() != _quarantine_dst(a["src"], plan_id, a["location"], a["relpath"]).lower():
                    msg = "not purged: path is not where apply put this file"
                elif not _no_links_below_qroot(dst):
                    msg = "not purged: a quarantine folder on the path is a link/junction (or missing)"
                else:
                    kpath = cfg.locations[keeper["location"]].full_path(keeper["relpath"])
                    kst = _stat(kpath)
                    dst_st = _lstat(dst)
                    if ("\\" + QDIR.lower() + "\\") in kpath.lower() or kpath.lower() == dst.lower():
                        msg = "not purged: kept copy path is inside quarantine"
                    elif kst is None:
                        msg = "not purged: kept copy missing"
                    elif kst.st_size != keeper["size"]:
                        msg = "not purged: kept copy size changed"
                    elif not _keeper_ok(kpath, kst, keeper, h, khash):
                        msg = "not purged: kept copy changed (hash differs)"
                    elif dst_st is None:
                        msg = "not purged: quarantined file missing"
                    elif not stat_mod.S_ISREG(dst_st.st_mode) or (
                            getattr(dst_st, "st_file_attributes", 0) & 0x400):
                        msg = "not purged: quarantined path is not a regular file"
                    elif dst_st.st_size != a["size"]:
                        msg = "not purged: quarantined file size differs"
                    elif _same_file(kst, dst_st):
                        msg = "not purged: quarantined file is the kept copy itself"
                    else:
                        # intent first: if the process dies after the delete, the next run records it as purged
                        con.execute("UPDATE actions SET message=? WHERE id=?", (PURGING, a["id"]))
                        con.commit()
                        os.remove(long_path(dst))
                        status, msg = "purged", "deleted by Empty quarantine"
            except Exception as e:  # noqa: BLE001
                msg = f"not purged: {type(e).__name__}: {e}"
            t = time.time()
            # csv before the DB: a crash in between is repaired by the PURGING marker on the next run
            out.writerow([a["id"], a["src"], dst, a["size"], status, msg,
                          time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))])
            fh.flush()
            if status == "purged":
                purged += 1
                vol = _qvol(dst)
                freed[vol] = freed.get(vol, 0) + (a["size"] or 0)
                con.execute("UPDATE actions SET status='purged', message=?, at=? WHERE id=?", (msg, t, a["id"]))
                con.commit()
                _prune_quarantine(dst)
            else:
                failed += 1
                con.execute("UPDATE actions SET message=? WHERE id=?", (msg, a["id"]))
                con.commit()
                print(f"  {msg}: {dst}")
    for vol, b in sorted(freed.items()):
        print(f"  freed {b / 1e9:,.2f} GB on {vol}")
    print(f"purge {plan_id}: {purged} deleted, {failed} kept (failed checks), "
          f"{sum(freed.values()) / 1e9:,.2f} GB freed" + (", cancelled" if was_cancelled else ""))
    return {"purged": purged, "failed": failed, "freed": freed, "cancelled": was_cancelled}


def _lstat(path: str):
    try:
        return os.lstat(long_path(path))
    except OSError:
        return None


def _purge_cull_one(cfg: Config, con: sqlite3.Connection, a, plan_id: str) -> tuple[str, str]:
    """Empty quarantine for a cull plan: the same path/link checks as for duplicates, but no kept copy (the
    owner chose deletion). The quarantined file must match the size and hash recorded when it was moved;
    it is re-hashed only if its size/mtime differ from that time (a rename keeps both)."""
    dst = a["dst"]
    if a["location"] not in cfg.locations:
        return "moved", "not purged: location is disabled or unknown in the config"
    if not cfg.is_media(a["kind"]):
        return "moved", "not purged: only photos/videos can be deleted by a cull plan"
    if cfg.role_of(a["location"], a["relpath"], a["kind"]) not in CULL_ROLES:
        return "moved", "not purged: file is not from a target or media-master location"
    if not a["full_hash"]:
        return "moved", "not purged: no hash was recorded when the file was moved"
    if not _in_plan_quarantine(dst, plan_id):
        return "moved", "not purged: path is not inside this plan's _CO_Quarantine folder"
    if dst.lower() != _quarantine_dst(a["src"], plan_id, a["location"], a["relpath"]).lower():
        return "moved", "not purged: path is not where apply put this file"
    if not _no_links_below_qroot(dst):
        return "moved", "not purged: a quarantine folder on the path is a link/junction (or missing)"
    dst_st = _lstat(dst)
    if dst_st is None:
        return "moved", "not purged: quarantined file missing"
    if not stat_mod.S_ISREG(dst_st.st_mode) or (getattr(dst_st, "st_file_attributes", 0) & 0x400):
        return "moved", "not purged: quarantined path is not a regular file"
    if dst_st.st_size != a["size"]:
        return "moved", "not purged: quarantined file size differs"
    if dst_st.st_mtime_ns != a["f_mtime"] and _full_hash(dst) != a["full_hash"]:
        return "moved", "not purged: quarantined file changed (hash differs from the one recorded at move)"
    # intent first: if the process dies after the delete, the next run records it as purged
    con.execute("UPDATE actions SET message=? WHERE id=?", (PURGING, a["id"]))
    con.commit()
    os.remove(long_path(dst))
    return "purged", "deleted by Empty quarantine (cull plan)"


def _keeper_ok(kpath: str, kst, keeper, h: str, memo: dict) -> bool:
    """Kept copy still holds the group's content: fast path when nothing changed, else re-hash it."""
    if (kst.st_mtime_ns == keeper["mtime_ns"] and keeper["full_hash"] == h and not keeper["missing"]
            and keeper["hashed_mtime_ns"] == keeper["mtime_ns"]):
        return True
    key = f"{kpath.lower()}|{kst.st_size}|{kst.st_mtime_ns}"
    if key not in memo:
        memo[key] = _full_hash(kpath)
    return memo[key] == h
