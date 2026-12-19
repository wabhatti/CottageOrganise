"""Step 2: staged hashing (partial then full), only for files that can be duplicates of a target file."""
from __future__ import annotations

import os
import sqlite3
import struct
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from blake3 import blake3

from .config import Config, long_path
from .db import log_error

CHUNK = 1 << 20
COMMIT_EVERY = 200
PROGRESS_SECS = 5.0
MAX_WORKERS = 16

Item = tuple  # (id, location, relpath, size, mtime_ns)


def partial_hash(path: str, size: int, partial_bytes: int) -> str:
    h = blake3()
    h.update(struct.pack("<Q", size))
    with open(long_path(path), "rb") as f:
        if size <= 2 * partial_bytes:
            h.update(f.read())
        else:
            h.update(f.read(partial_bytes))
            f.seek(size - partial_bytes)
            h.update(f.read(partial_bytes))
    return h.hexdigest()


def full_hash(path: str) -> str:
    h = blake3()
    with open(long_path(path), "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


# ---- candidate selection ---------------------------------------------------------------------

def _kind_sql(kinds: list[str] | None, alias: str = "") -> tuple[str, list]:
    if not kinds:
        return "", []
    return f" AND {alias}kind IN ({','.join('?' * len(kinds))})", list(kinds)


def _has_target(cfg: Config, members: list[tuple], kind_idx: int) -> bool:
    return any(cfg.role_of(m[1], m[2], m[kind_idx]) == "target" for m in members)


def _enabled(cfg: Config, rows: list[tuple]) -> list[tuple]:
    """Rows of disabled / unknown locations are treated as absent."""
    return [m for m in rows if m[1] in cfg.locations]


def _size_candidates(cfg: Config, con: sqlite3.Connection, kinds: list[str] | None) -> list[tuple]:
    """Rows (id, location, relpath, size, mtime_ns, partial_hash, hashed_mtime_ns) in dup-size groups with a target."""
    ks, kp = _kind_sql(kinds)
    kf, kfp = _kind_sql(kinds, "f.")
    sql = (
        "SELECT f.id, f.location, f.relpath, f.size, f.mtime_ns, f.partial_hash, f.hashed_mtime_ns, f.kind "
        "FROM files f JOIN (SELECT size FROM files WHERE missing=0 AND size>0" + ks +
        " GROUP BY size HAVING COUNT(*)>=2) g ON f.size=g.size WHERE f.missing=0" + kf)
    by_size: dict[int, list[tuple]] = defaultdict(list)
    for r in con.execute(sql, kp + kfp):
        by_size[r[3]].append(tuple(r))
    out = []
    for ms in by_size.values():
        ms = _enabled(cfg, ms)
        if len(ms) >= 2 and _has_target(cfg, ms, 7):
            out += ms
    return out


def _collision_candidates(cfg: Config, con: sqlite3.Connection, kinds: list[str] | None) -> list[tuple]:
    """Rows (id, location, relpath, size, mtime_ns, full_hash, hashed_mtime_ns) whose (size, partial) group has a target."""
    valid = " AND partial_hash IS NOT NULL AND hashed_mtime_ns=mtime_ns"
    ks, kp = _kind_sql(kinds)
    kf, kfp = _kind_sql(kinds, "f.")
    sql = (
        "SELECT f.id, f.location, f.relpath, f.size, f.mtime_ns, f.full_hash, f.hashed_mtime_ns, f.partial_hash, f.kind "
        "FROM files f JOIN (SELECT size, partial_hash FROM files WHERE missing=0 AND size>0" + valid + ks +
        " GROUP BY size, partial_hash HAVING COUNT(*)>=2) g "
        "ON f.size=g.size AND f.partial_hash=g.partial_hash "
        "WHERE f.missing=0 AND f.hashed_mtime_ns=f.mtime_ns" + kf)
    groups: dict[tuple, list[tuple]] = defaultdict(list)
    for r in con.execute(sql, kp + kfp):
        groups[(r[3], r[7])].append(tuple(r))
    out = []
    for ms in groups.values():
        ms = _enabled(cfg, ms)
        if len(ms) >= 2 and _has_target(cfg, ms, 8):
            out += ms
    return out


# ---- execution -------------------------------------------------------------------------------

def _work(cfg: Config, stage: str, item: Item) -> tuple:
    """Runs in a worker thread: returns (kind, id, payload...). Never touches the DB."""
    fid, locname, rel, size, mtime = item
    path = cfg.locations[locname].full_path(rel)
    try:
        st = os.stat(long_path(path))
        if st.st_size != size or st.st_mtime_ns != mtime:
            return ("err", fid, locname, rel, "changed since scan")
        digest = partial_hash(path, size, cfg.partial_bytes) if stage == "partial" else full_hash(path)
        return ("ok", fid, digest, mtime)
    except OSError as e:
        return ("err", fid, locname, rel, str(e))


def _write(con: sqlite3.Connection, stage: str, res: tuple) -> None:
    if res[0] == "err":
        log_error(con, None, res[2], res[3], "hash", res[4])
    elif stage == "partial":
        # a fresh partial hash invalidates any full hash recorded for a different mtime
        con.execute(
            "UPDATE files SET partial_hash=?, full_hash=CASE WHEN hashed_mtime_ns=? THEN full_hash END, "
            "hashed_mtime_ns=? WHERE id=?", (res[2], res[3], res[3], res[1]))
    else:
        con.execute("UPDATE files SET full_hash=?, hashed_mtime_ns=? WHERE id=?", (res[2], res[3], res[1]))


def _run_stage(cfg: Config, con: sqlite3.Connection, stage: str, items: list[Item],
               cancel: threading.Event | None = None) -> None:
    if not items:
        print(f"[hash {stage}] nothing to do", flush=True)
        return
    per_loc: dict[str, deque] = defaultdict(deque)
    for it in sorted(items, key=lambda i: (i[1], i[2])):
        per_loc[it[1]].append(it)
    w_loc = max(1, min(cfg.threads_per_root, MAX_WORKERS // len(per_loc)))
    est = (lambda s: min(s, 2 * cfg.partial_bytes)) if stage == "partial" else (lambda s: s)
    total_n, total_b = len(items), sum(est(i[3]) for i in items)
    done_n = done_b = since_commit = 0
    t0 = last = time.monotonic()
    inflight: dict = {}
    count = defaultdict(int)
    pool = ThreadPoolExecutor(max_workers=w_loc * len(per_loc))
    try:
        while True:
            stopping = cancel is not None and cancel.is_set()
            for loc, dq in per_loc.items():
                while dq and count[loc] < w_loc and not stopping:
                    it = dq.popleft()
                    inflight[pool.submit(_work, cfg, stage, it)] = it
                    count[loc] += 1
            if not inflight:
                break
            finished, _ = wait(inflight, timeout=1, return_when=FIRST_COMPLETED)
            for fut in finished:
                it = inflight.pop(fut)
                count[it[1]] -= 1
                _write(con, stage, fut.result())
                done_n += 1
                done_b += est(it[3])
                since_commit += 1
            if since_commit >= COMMIT_EVERY:
                con.commit()
                since_commit = 0
            now = time.monotonic()
            if now - last >= PROGRESS_SECS:
                mbs = done_b / 1e6 / max(now - t0, 1e-9)
                print(f"[hash {stage}] {done_n:,}/{total_n:,} files, "
                      f"{done_b / 1e9:,.1f}/{total_b / 1e9:,.1f} GB, {mbs:,.0f} MB/s", flush=True)
                last = now
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        for fut in list(inflight):  # results that completed before shutdown
            if fut.done() and not fut.cancelled():
                _write(con, stage, fut.result())
        con.commit()
    if cancel is not None and cancel.is_set() and done_n < total_n:
        print(f"[hash {stage}] cancelled after {done_n:,}/{total_n:,} files", flush=True)
        return
    print(f"[hash {stage}] finished {done_n:,}/{total_n:,} files, {done_b / 1e9:,.1f} GB", flush=True)


def run_hash(cfg: Config, con: sqlite3.Connection, location_names: list[str] | None,
             kinds: list[str] | None, cancel: threading.Event | None = None) -> None:
    selected = {l.name for l in cfg.select(location_names)}

    # Stage 1: partial hashes for same-size candidates.
    todo = [(r[0], r[1], r[2], r[3], r[4]) for r in _size_candidates(cfg, con, kinds)
            if r[1] in selected and not (r[5] is not None and r[6] == r[4])]
    print(f"[hash partial] {len(todo):,} files need a partial hash", flush=True)
    _run_stage(cfg, con, "partial", todo, cancel)
    if cancel is not None and cancel.is_set():
        print("[hash] cancelled", flush=True)
        return

    # Stage 2: full hashes for (size, partial) collisions.
    todo = [(r[0], r[1], r[2], r[3], r[4]) for r in _collision_candidates(cfg, con, kinds)
            if r[1] in selected and not (r[5] is not None and r[6] == r[4])]
    print(f"[hash full] {len(todo):,} files need a full hash", flush=True)
    _run_stage(cfg, con, "full", todo, cancel)
