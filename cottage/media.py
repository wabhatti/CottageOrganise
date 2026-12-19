"""Stage 3: read photo/video metadata with ExifTool and resolve capture dates into the `media` table."""
from __future__ import annotations

import json
import os
import subprocess
import time

from . import dates, db
from .tools import CREATE_NO_WINDOW, ExifTool, ToolMissingError, ffprobe_path

BATCH = 200
TAGS = ["DateTimeOriginal", "CreateDate", "ModifyDate", "MediaCreateDate", "TrackCreateDate",
        "CreationDate", "Make", "Model", "ImageWidth", "ImageHeight", "Orientation", "Duration"]
_DATE_TAGS = ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate", "CreationDate")
_FFPROBE_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}

_UPSERT = """
INSERT INTO media(file_id, capture_dt, date_source, make, model, width, height, duration_s,
                  orientation, raw_json, read_mtime_ns)
VALUES (?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(file_id) DO UPDATE SET capture_dt=excluded.capture_dt, date_source=excluded.date_source,
  make=excluded.make, model=excluded.model, width=excluded.width, height=excluded.height,
  duration_s=excluded.duration_s, orientation=excluded.orientation, raw_json=excluded.raw_json,
  read_mtime_ns=excluded.read_mtime_ns
"""


def _num(v, cast):
    try:
        return cast(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _str(v):
    if v is None:
        return None
    s = str(v).strip("\x00 ").strip()
    return s or None


def _ffprobe_meta(path: str) -> dict:
    """creation_time + duration for containers ExifTool could not date. Empty dict on failure."""
    try:
        r = subprocess.run(
            [ffprobe_path(), "-v", "quiet", "-print_format", "json", "-show_format", path],
            capture_output=True, timeout=60, creationflags=CREATE_NO_WINDOW,
        )
        fmt = json.loads(r.stdout.decode("utf-8", "replace") or "{}").get("format", {})
    except ToolMissingError:
        return {}
    except Exception:
        return {}
    out = {}
    ct = (fmt.get("tags") or {}).get("creation_time")
    if ct:
        out["MediaCreateDate"] = ct
    if fmt.get("duration"):
        out["Duration"] = fmt["duration"]
    return out


def _pending(con, locs: list[str]) -> list:
    q = ",".join("?" * len(locs))
    return con.execute(
        f"""SELECT f.id, f.location, f.relpath, f.name, f.ext, f.kind, f.mtime_ns
            FROM files f LEFT JOIN media m ON m.file_id = f.id
            WHERE f.missing = 0 AND f.kind IN ('image','video') AND f.location IN ({q})
              AND (m.file_id IS NULL OR m.read_mtime_ns IS NOT f.mtime_ns)
            ORDER BY f.location, f.relpath""", locs).fetchall()


def run_media(cfg, con, location_names: list[str] | None, cancel=None) -> None:
    selected = cfg.select(location_names)
    reachable = []
    for loc in selected:
        if os.path.isdir(loc.root):
            reachable.append(loc.name)
        else:
            print(f"[media] skipping {loc.name}: root {loc.root} is not reachable")
    if not reachable:
        print("[media] nothing to do (no reachable locations)")
        return
    rows = _pending(con, reachable)
    total = len(rows)
    print(f"[media] {total} image/video files need metadata")
    if not total:
        return

    done = errs = 0
    t0 = last = time.time()
    with ExifTool() as et:
        for i in range(0, total, BATCH):
            if cancel is not None and cancel.is_set():
                print(f"[media] cancelled after {done}/{total} files", flush=True)
                break
            chunk = rows[i:i + BATCH]
            paths = [cfg.locations[r["location"]].full_path(r["relpath"]) for r in chunk]
            results = et.read(paths, TAGS)
            for r, path, meta in zip(chunk, paths, results):
                try:
                    meta = dict(meta)
                    meta.pop("SourceFile", None)
                    err = meta.pop("Error", None)
                    if err:
                        db.log_error(con, None, r["location"], r["relpath"], "media", err)
                        errs += 1
                    if (r["kind"] == "video" and r["ext"] in _FFPROBE_EXTS
                            and not any(meta.get(t) for t in _DATE_TAGS)):
                        for k, v in _ffprobe_meta(path).items():
                            meta.setdefault(k, v)
                    cap, src = dates.resolve_capture(meta, r["relpath"], r["name"], r["mtime_ns"], r["kind"])
                    con.execute(_UPSERT, (
                        r["id"], cap, src, _str(meta.get("Make")), _str(meta.get("Model")),
                        _num(meta.get("ImageWidth"), int), _num(meta.get("ImageHeight"), int),
                        _num(meta.get("Duration"), float), _num(meta.get("Orientation"), int),
                        json.dumps(meta, separators=(",", ":"), ensure_ascii=False, default=str),
                        r["mtime_ns"]))
                except Exception as e:
                    db.log_error(con, None, r["location"], r["relpath"], "media", f"{type(e).__name__}: {e}")
                    errs += 1
            con.commit()
            done += len(chunk)
            now = time.time()
            if now - last >= 5 or done == total:
                last = now
                rate = done / max(now - t0, 1e-6)
                print(f"[media] {done}/{total} files ({rate:.1f}/s, {errs} errors)", flush=True)
