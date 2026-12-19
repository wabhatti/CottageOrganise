"""Step 1: read-only catalogue scan, plus the `status` summary."""
from __future__ import annotations

import os
import queue
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .config import Config, Location, long_path
from .db import log_error

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
# Cloud-files placeholders (Qsync, OneDrive): content may live only on the server and be recalled on read.
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_NOT_LOCAL = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
IO_REPARSE_TAG_CLOUD = 0x9000001A
IO_REPARSE_TAG_CLOUD_MASK = 0x0000F000
_NS_MIN, _NS_MAX = -(2**63), 2**63 - 1
BATCH_ROWS = 2000
PROGRESS_SECS = 5.0

Row = tuple  # (relpath, name, ext, kind, size, mtime_ns, ctime_ns)

DELETE_MEDIA_SQL = (
    "DELETE FROM media WHERE file_id IN (SELECT id FROM files WHERE location=? AND relpath=? "
    "AND (size!=? OR mtime_ns!=?))"
)
UPSERT_SQL = """
INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, ctime_ns,
                  first_seen_scan, last_seen_scan, missing)
VALUES (?,?,?,?,?,?,?,?,?,?,0)
ON CONFLICT(location, relpath) DO UPDATE SET
  name=excluded.name, ext=excluded.ext, kind=excluded.kind, ctime_ns=excluded.ctime_ns,
  partial_hash=CASE WHEN size=excluded.size AND mtime_ns=excluded.mtime_ns THEN partial_hash END,
  full_hash=CASE WHEN size=excluded.size AND mtime_ns=excluded.mtime_ns THEN full_hash END,
  hashed_mtime_ns=CASE WHEN size=excluded.size AND mtime_ns=excluded.mtime_ns THEN hashed_mtime_ns END,
  size=excluded.size, mtime_ns=excluded.mtime_ns,
  last_seen_scan=excluded.last_seen_scan, missing=0
"""


def _join(rel: str, name: str) -> str:
    return rel + "\\" + name if rel else name


def is_cloud_tag(tag: int) -> bool:
    """True for IO_REPARSE_TAG_CLOUD and CLOUD_1..CLOUD_F (sync folders such as Qsync and OneDrive)."""
    return (tag & ~IO_REPARSE_TAG_CLOUD_MASK) == IO_REPARSE_TAG_CLOUD


def _walkable_dir(st) -> bool:
    """Plain directories, and cloud-sync folders; never junctions, symlinks or other reparse points."""
    if not getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return is_cloud_tag(getattr(st, "st_reparse_tag", 0))


def _read_dir(cfg: Config, loc: Location, rel: str):
    """List one directory. Returns (rows, subdir_relpaths, errors[(relpath, msg, dir_failed)])."""
    rows: list[Row] = []
    subdirs: list[str] = []
    errs: list[tuple[str, str, bool]] = []
    try:
        it = os.scandir(long_path(loc.full_path(rel)))
    except OSError as e:
        return rows, subdirs, [(rel, f"scandir: {e}", True)]
    with it:
        while True:
            try:
                entry = next(it)
            except StopIteration:
                break
            except OSError as e:
                errs.append((rel, f"scandir iterate: {e}", True))
                break
            name = entry.name
            child = _join(rel, name)
            try:
                if entry.is_dir(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    if _walkable_dir(st) and not cfg.is_excluded_dir(loc, name, child):
                        subdirs.append(child)
                elif entry.is_file(follow_symlinks=False):
                    if cfg.is_excluded_file(name):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if getattr(st, "st_file_attributes", 0) & _NOT_LOCAL:
                        # Online-only placeholder: reading it would download it. Never catalogue or hash it.
                        errs.append((child, "online-only (cloud placeholder), skipped", False))
                        continue
                    ext = os.path.splitext(name)[1].lower()
                    ctime = getattr(st, "st_birthtime_ns", None) or st.st_ctime_ns
                    mtime = st.st_mtime_ns
                    if not (_NS_MIN <= mtime <= _NS_MAX) or not (_NS_MIN <= ctime <= _NS_MAX):
                        # Corrupt timestamps (e.g. year > 2262) do not fit SQLite INTEGER: clamp, log, keep the file.
                        errs.append((child, f"timestamp out of range (mtime_ns={mtime}, ctime_ns={ctime}); clamped", False))
                        mtime = min(max(mtime, _NS_MIN), _NS_MAX)
                        ctime = min(max(ctime, _NS_MIN), _NS_MAX)
                    rows.append((child, name, ext, cfg.kind_of(child, ext),
                                 st.st_size, mtime, ctime))
            except OSError as e:
                errs.append((child, f"stat: {e}", False))
    return rows, subdirs, errs


def _put(q: queue.Queue, stop: threading.Event, item) -> None:
    while not stop.is_set():
        try:
            q.put(item, timeout=0.5)
            return
        except queue.Full:
            pass


def _walk(cfg: Config, loc: Location, start: str, q: queue.Queue, stop: threading.Event) -> None:
    """Iterative walk of one subtree; pushes ('batch', dir, rows, errs) then ('done',)."""
    stack = [start]
    try:
        while stack and not stop.is_set():
            rel = stack.pop()
            rows, subdirs, errs = _read_dir(cfg, loc, rel)
            stack.extend(subdirs)
            if rows or errs:
                _put(q, stop, ("batch", rel, rows, errs))
    except Exception as e:  # unexpected: report, never kill the scan
        _put(q, stop, ("batch", start, [], [(start, f"walker: {e!r}", True)]))
    finally:
        _put(q, stop, ("done",))


class _Writer:
    """Main-thread DB writer for one location scan."""

    def __init__(self, con: sqlite3.Connection, loc: Location, scan_id: int):
        self.con, self.loc, self.scan_id = con, loc, scan_id
        self.buf: list[Row] = []
        self.files = 0
        self.bytes = 0
        self.failed_dirs: list[str] = []
        self.current = ""

    def add(self, rel: str, rows: list[Row], errs: list[tuple[str, str, bool]]) -> None:
        self.current = rel
        for relpath, msg, dir_failed in errs:
            log_error(self.con, self.scan_id, self.loc.name, relpath, "scan", msg)
            if dir_failed:
                self.failed_dirs.append(relpath)
        self.buf.extend(rows)
        self.files += len(rows)
        self.bytes += sum(r[4] for r in rows)
        if len(self.buf) >= BATCH_ROWS:
            self.flush()

    def flush(self) -> None:
        n, sid = self.loc.name, self.scan_id
        self.con.executemany(DELETE_MEDIA_SQL, [(n, r[0], r[4], r[5]) for r in self.buf])
        self.con.executemany(
            UPSERT_SQL, [(n, r[0], r[1], r[2], r[3], r[4], r[5], r[6], sid, sid) for r in self.buf])
        self.buf = []
        self.con.commit()


def _progress(loc: Location, w: _Writer) -> None:
    print(f"[scan {loc.name}] {w.files:,} files, {w.bytes / 1e9:,.1f} GB, in {w.current[-80:]}", flush=True)


def _finish(con: sqlite3.Connection, loc: Location, scan_id: int, w: _Writer, status: str) -> None:
    if status == "done":
        # Rows below directories we could not read were not really "seen"; keep them present.
        for d in w.failed_dirs:
            con.execute(
                "UPDATE files SET last_seen_scan=? WHERE location=? AND substr(relpath,1,?)=?",
                (scan_id, loc.name, len(d) + 1, d + "\\") if d else (scan_id, loc.name, 0, ""))
        con.execute(
            "UPDATE files SET missing=1 WHERE location=? AND missing=0 AND last_seen_scan IS NOT ?",
            (loc.name, scan_id))
    con.execute("UPDATE scans SET status=?, finished=?, files_seen=?, bytes_seen=? WHERE id=?",
                (status, time.time(), w.files, w.bytes, scan_id))
    con.commit()


def _scan_location(cfg: Config, con: sqlite3.Connection, loc: Location,
                   cancel: threading.Event | None = None) -> None:
    try:
        reachable = os.path.isdir(long_path(loc.root))
    except OSError:
        reachable = False
    if not reachable:
        print(f"skipped: {loc.name} unreachable ({loc.root})", flush=True)
        return
    cur = con.execute("INSERT INTO scans(location, started, status) VALUES (?,?,'running')",
                      (loc.name, time.time()))
    scan_id = cur.lastrowid
    con.commit()
    w = _Writer(con, loc, scan_id)
    print(f"[scan {loc.name}] start {loc.root}", flush=True)

    rows, subdirs, errs = _read_dir(cfg, loc, "")
    if any(e[2] for e in errs):  # root itself unreadable
        w.add("", rows, errs)
        w.flush()
        _finish(con, loc, scan_id, w, "failed")
        print(f"[scan {loc.name}] FAILED to list root", flush=True)
        return
    w.add("", rows, errs)

    q: queue.Queue = queue.Queue(maxsize=200)
    stop = threading.Event()
    pool = ThreadPoolExecutor(max_workers=max(1, cfg.threads_per_root))
    status = "done"
    try:
        for d in subdirs:
            pool.submit(_walk, cfg, loc, d, q, stop)
        remaining = len(subdirs)
        last = time.monotonic()
        while remaining:
            if cancel is not None and cancel.is_set():
                status = "cancelled"  # like 'interrupted': files not seen are NOT marked missing
                break
            try:
                item = q.get(timeout=1)
            except queue.Empty:
                item = None
            if item is not None:
                if item[0] == "done":
                    remaining -= 1
                else:
                    w.add(item[1], item[2], item[3])
            if time.monotonic() - last >= PROGRESS_SECS:
                _progress(loc, w)
                last = time.monotonic()
    except KeyboardInterrupt:
        status = "interrupted"
        raise
    except Exception:
        status = "failed"  # never mark files missing after an unexpected error
        raise
    finally:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
        try:
            w.flush()
        except Exception as e:  # noqa: BLE001
            status = "failed"
            con.rollback()
            print(f"[scan {loc.name}] could not write last batch: {e}", flush=True)
        _finish(con, loc, scan_id, w, status)
        print(f"[scan {loc.name}] {status}: {w.files:,} files, {w.bytes / 1e9:,.1f} GB", flush=True)


def run_scan(cfg: Config, con: sqlite3.Connection, location_names: list[str] | None,
             cancel: threading.Event | None = None) -> None:
    failed = []
    for loc in cfg.select(location_names):
        if cancel is not None and cancel.is_set():
            print("[scan] cancelled", flush=True)
            break
        try:
            _scan_location(cfg, con, loc, cancel)
        except Exception as e:  # noqa: BLE001 - one bad location must not stop the others
            failed.append(loc.name)
            print(f"[scan {loc.name}] FAILED: {type(e).__name__}: {e}", flush=True)
    if failed:
        print(f"locations that failed: {', '.join(failed)} (re-run `cottage scan --location ...`)", flush=True)


def status(cfg: Config, con: sqlite3.Connection) -> None:
    hdr = f"{'location':<16}{'role':<10}{'files':>12}{'GB':>10}{'partial':>10}{'full':>10}{'media':>9}  {'last scan':<22}{'errors':>7}"
    print(hdr)
    print("-" * len(hdr))
    tot_files = tot_bytes = tot_err = 0
    for loc in cfg.locations.values():
        n, b, p, f = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(size),0), COUNT(partial_hash), COUNT(full_hash) "
            "FROM files WHERE location=? AND missing=0", (loc.name,)).fetchone()
        m = con.execute(
            "SELECT COUNT(*) FROM media WHERE file_id IN (SELECT id FROM files WHERE location=? AND missing=0)",
            (loc.name,)).fetchone()[0]
        s = con.execute("SELECT finished, status FROM scans WHERE location=? ORDER BY id DESC LIMIT 1",
                        (loc.name,)).fetchone()
        when = "never"
        if s:
            when = (time.strftime("%Y-%m-%d %H:%M", time.localtime(s[0])) if s[0] else "-") + f" {s[1]}"
        e = con.execute("SELECT COUNT(*) FROM errors WHERE location=?", (loc.name,)).fetchone()[0]
        print(f"{loc.name:<16}{loc.role:<10}{n:>12,}{b / 1e9:>10,.1f}{p:>10,}{f:>10,}{m:>9,}  {when:<22}{e:>7,}")
        tot_files += n
        tot_bytes += b
        tot_err += e
    print("-" * len(hdr))
    print(f"{'TOTAL':<26}{tot_files:>12,}{tot_bytes / 1e9:>10,.1f}{'':>29}  {'':<22}{tot_err:>7,}")
