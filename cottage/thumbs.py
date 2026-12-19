"""Thumbnail service for the read-only viewer. Source files are only ever opened for reading;
the only thing written is the cache under data/thumbs/."""
from __future__ import annotations

import io
import os
import re
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageOps, ImageStat

from . import tools
from .config import Config, long_path

SIZES = (256, 1024)
JPEG_QUALITY = 82
FAIL_TTL_S = 7 * 86400
EXIF_TIMEOUT = 20
FFMPEG_TIMEOUT = 30
MAX_PARALLEL = 4
EXISTS_TIMEOUT = 5.0     # a source on an unreachable share is skipped after this many seconds
OFFLINE_TTL = 60.0       # ...and that share is not probed again for this long
DARK_LUMA = 28.0          # mean luma below this = (nearly) black frame -> try a later point
VIDEO_WINDOW_FRAMES = 40  # frames the ffmpeg `thumbnail` filter picks the most representative one from

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".m4v", ".mpg", ".mpeg", ".3gp", ".mts", ".m2ts",
              ".webm", ".flv", ".ts", ".vob", ".mod"}
HASH_RE = re.compile(r"^[0-9a-f]{64}$")

_sem = threading.Semaphore(MAX_PARALLEL)
_locks: dict[str, list] = {}  # key -> [Lock, users]; entries are dropped when no request uses them
_locks_guard = threading.Lock()
_offline: dict[str, float] = {}  # \\server\share (lower) -> time it was found unreachable
_probe_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="thumb-probe")


class ThumbError(Exception):
    pass


# ---------------------------------------------------------------- paths / markers
def thumbs_root(cfg: Config) -> Path:
    return Path(cfg.data_dir) / "thumbs"


def thumb_path(full_hash: str, size: int, root: Path | None = None) -> Path:
    if size not in SIZES:
        raise ValueError(f"bad size {size}")
    if not HASH_RE.match(full_hash):
        raise ValueError("bad hash")
    base = root if root is not None else Path(__file__).resolve().parent.parent / "data" / "thumbs"
    return base / str(size) / full_hash[:2] / f"{full_hash}.jpg"


def file_thumb_path(root: Path, file_id: int, size: int, mtime_ns: int) -> Path:
    return root / str(size) / "id" / f"id{file_id}-{size}-{mtime_ns}.jpg"


def _fail_marker(jpg: Path) -> Path:
    return jpg.with_suffix(".fail")


def kind_of_ext(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    return "image" if ext in IMAGE_EXTS else "?"


def placeholder_svg(kind: str = "?") -> bytes:
    label = {"video": "video", "image": "image"}.get(kind, "?")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">'
            f'<rect width="256" height="256" fill="#eceff3"/><rect x="8" y="8" width="240" height="240" rx="10" '
            f'fill="none" stroke="#c5ccd6" stroke-width="3" stroke-dasharray="8 6"/>'
            f'<text x="128" y="138" font-family="Segoe UI,Arial,sans-serif" font-size="30" text-anchor="middle" '
            f'fill="#8a94a3">{label}</text></svg>').encode()


# ---------------------------------------------------------------- source selection
def _rank(loc_root: str, media_reference: bool) -> int:
    if media_reference:
        return 2
    return 0 if re.match(r"^[A-Za-z]:", loc_root) else 1


def sources_for_hash(cfg: Config, con: sqlite3.Connection, full_hash: str) -> list[str]:
    """Known copies of this content, best (fastest) first. Paths come from the DB only."""
    cands: list[tuple[int, str]] = []
    for r in con.execute("SELECT location, relpath FROM files WHERE full_hash=? AND missing=0", (full_hash,)):
        loc = cfg.locations.get(r["location"])
        if loc is None:
            continue
        cands.append((_rank(loc.root, loc.media_reference), loc.full_path(r["relpath"])))
    for r in con.execute("SELECT dst FROM actions WHERE full_hash=? AND status='moved'", (full_hash,)):
        cands.append((1, r["dst"]))
    cands.sort(key=lambda t: t[0])
    seen, out = set(), []
    for _, p in cands:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def source_for_file(cfg: Config, con: sqlite3.Connection, file_id: int):
    r = con.execute("SELECT location, relpath, mtime_ns FROM files WHERE id=?", (file_id,)).fetchone()
    if r is None:
        return None
    loc = cfg.locations.get(r["location"])
    if loc is None:
        return None
    return loc.full_path(r["relpath"]), r["mtime_ns"]


_SHARE_RE = re.compile(r"^\\\\[^\\]+\\[^\\]+")


def _share_of(path: str) -> str | None:
    m = _SHARE_RE.match(path)
    return m.group(0).lower() if m else None


def _raw_exists(path: str) -> bool:
    return os.path.exists(long_path(path))


def source_exists(path: str) -> bool:
    """os.path.exists that cannot hang a request on an offline network share: UNC probes run with a
    timeout and a share that timed out is treated as offline for OFFLINE_TTL seconds."""
    share = _share_of(path)
    if share is None:
        return _raw_exists(path)
    t = _offline.get(share)
    if t is not None and time.time() - t < OFFLINE_TTL:
        return False
    try:
        return _probe_pool.submit(_raw_exists, path).result(timeout=EXISTS_TIMEOUT)
    except FutureTimeout:
        _offline[share] = time.time()
        return False


def duration_for_hash(con: sqlite3.Connection, full_hash: str) -> float | None:
    r = con.execute("SELECT MAX(m.duration_s) FROM files f JOIN media m ON m.file_id=f.id WHERE f.full_hash=?",
                    (full_hash,)).fetchone()
    return r[0] if r and r[0] else None


def duration_for_file(con: sqlite3.Connection, file_id: int) -> float | None:
    r = con.execute("SELECT duration_s FROM media WHERE file_id=?", (file_id,)).fetchone()
    return r[0] if r and r[0] else None


# ---------------------------------------------------------------- generation
def _run(cmd: list[str], timeout: float, input: bytes | None = None, cwd: str | None = None) -> bytes:
    """Run a tool, return stdout. On timeout the whole process tree is killed (exiftool.exe is a launcher
    whose perl.exe child would otherwise keep the pipes open and hang the request), then TimeoutExpired."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd,
                         creationflags=tools.CREATE_NO_WINDOW)
    try:
        out, _ = p.communicate(input, timeout=timeout)
        return out
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        raise
    finally:
        if p.poll() is None:
            _kill_tree(p)
        for f in (p.stdout, p.stdin):
            try:
                if f:
                    f.close()
            except OSError:
                pass


def _kill_tree(p: subprocess.Popen) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10, creationflags=tools.CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        p.kill()
        p.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _to_jpeg(im: Image.Image, size: int) -> bytes:
    im = ImageOps.exif_transpose(im)
    if im.mode != "RGB":
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        elif im.mode in ("I;16", "I;16L", "I;16B", "I"):
            im = im.point(lambda v: v / 256).convert("L").convert("RGB")
        else:
            im = im.convert("RGB")
    im.thumbnail((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue()


def _pillow_thumb(fp, size: int) -> bytes:
    with Image.open(fp) as im:
        if im.format == "JPEG":
            im.draft("RGB", (size * 2, size * 2))
        im.load()
        return _to_jpeg(im, size)


def _exiftool_bytes(src: str, tag: str) -> bytes:
    args = "\n".join(["-charset", "utf8", "-charset", "filename=utf8", "-api", "WindowsLongPath=1",
                      "-b", f"-{tag}", src]) + "\n"
    return _run([tools.exiftool_path(), "-@", "-"], EXIF_TIMEOUT, input=args.encode("utf-8"),
                cwd=str(tools.TOOLS_DIR / "exiftool"))


def _image_thumb(src: str, size: int) -> bytes:
    try:
        with open(long_path(src), "rb") as fh:
            return _pillow_thumb(fh, size)
    except Exception as first:
        err = first
    for tag in ("PreviewImage", "JpgFromRaw", "ThumbnailImage"):
        try:
            data = _exiftool_bytes(src, tag)
            if len(data) > 100:
                return _pillow_thumb(io.BytesIO(data), size)
        except tools.ToolMissingError:
            raise  # not a property of this file: don't remember it as a failure
        except subprocess.TimeoutExpired as e:
            err = e
            break  # the file is too slow to read; the next tag would time out as well
        except Exception as e:  # noqa: BLE001 - try the next embedded preview
            err = e
    raise ThumbError(f"cannot render image: {err}")


def video_seek(duration_s: float | None) -> float:
    """Where to grab the frame: ~10% in (1..60 s) so intros / fade-ins are skipped; 1 s when unknown."""
    if not duration_s or duration_s <= 0:
        return 1.0
    t = min(60.0, max(1.0, 0.1 * float(duration_s)))
    return t if t < duration_s * 0.9 else 0.0


def video_retry_points(duration_s: float | None) -> list[float]:
    """Later seek points tried only when the first frame is (nearly) black, e.g. a movie's title card."""
    if not duration_s or duration_s <= 0:
        return [10.0, 30.0]  # past the end of a short clip -> simply no frame, harmless
    d = float(duration_s)
    first = video_seek(d)
    return [t for t in (0.25 * d, 0.45 * d) if t > first + 1 and t < 0.9 * d]


def _luma(jpeg: bytes) -> float:
    try:
        with Image.open(io.BytesIO(jpeg)) as im:
            return ImageStat.Stat(im.convert("L")).mean[0]
    except Exception:  # noqa: BLE001 - unreadable frame counts as dark
        return 0.0


def _ffmpeg_frame(src: str, size: int, t: float) -> bytes:
    # -ss before -i = fast (keyframe) seek; `thumbnail` picks the most representative of the next N frames,
    # which avoids black / transition frames. 0:V:0 = first real video stream (not embedded cover art).
    vf = (f"thumbnail={VIDEO_WINDOW_FRAMES},"
          f"scale={size}:{size}:force_original_aspect_ratio=decrease:force_divisible_by=2")
    cmd = [tools.ffmpeg_path(), "-nostdin", "-v", "error", "-ss", f"{t:.3f}", "-i", src, "-map", "0:V:0",
           "-an", "-sn", "-dn", "-vf", vf, "-frames:v", "1", "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg",
           "pipe:1"]
    return _run(cmd, FFMPEG_TIMEOUT)


def _video_thumb(src: str, size: int, duration_s: float | None = None) -> bytes:
    path = src if len(src) < 250 else long_path(src)
    t = video_seek(duration_s)
    best, best_luma = b"", -1.0
    plan = [t, *video_retry_points(duration_s), 0.0] if t > 0 else [0.0]
    for ts in plan:
        if ts == 0.0 and best:
            break  # t=0 is only the last resort when nothing else produced a frame
        try:
            data = _ffmpeg_frame(path, size, ts)
        except subprocess.TimeoutExpired:
            break  # too slow to read (e.g. network); further seeks would time out as well
        if len(data) <= 100:
            continue
        lum = _luma(data)
        if lum > best_luma:
            best, best_luma = data, lum
        if lum >= DARK_LUMA:
            break  # good enough
    if best:
        return best
    raise ThumbError("ffmpeg produced no frame")


def generate_jpeg(src: str, size: int, duration_s: float | None = None) -> bytes:
    """Render a JPEG thumbnail of `src` (read-only access). Raises ThumbError on failure."""
    if kind_of_ext(src) == "video":
        return _video_thumb(src, size, duration_s)
    return _image_thumb(src, size)


# ---------------------------------------------------------------- cache orchestration
@contextmanager
def _keyed_lock(key: str):
    """Per-thumbnail lock; the entry is removed when its last user leaves so the dict cannot grow forever."""
    with _locks_guard:
        ent = _locks.get(key)
        if ent is None:
            ent = _locks[key] = [threading.Lock(), 0]
        ent[1] += 1
    try:
        with ent[0]:
            yield
    finally:
        with _locks_guard:
            ent[1] -= 1
            if ent[1] == 0 and _locks.get(key) is ent:
                del _locks[key]


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def get_thumb(jpg: Path, sources: list[str], size: int, duration_s: float | None = None):
    """Return ('file', Path) when a cached/generated jpg exists, else ('placeholder', kind).

    `sources` is the ordered list of candidate source paths (may be empty)."""
    if jpg.is_file():
        return "file", jpg
    kind = kind_of_ext(sources[0]) if sources else "?"
    marker = _fail_marker(jpg)
    try:
        if marker.is_file():
            if time.time() - marker.stat().st_mtime < FAIL_TTL_S:
                return "placeholder", kind
            marker.unlink()
    except OSError:
        pass
    existing = [s for s in sources if source_exists(s)]
    if not existing:
        return "placeholder", kind
    with _keyed_lock(str(jpg)):
        if jpg.is_file():  # made by a concurrent request while we waited
            return "file", jpg
        with _sem:
            last = None
            for src in existing:
                try:
                    data = generate_jpeg(src, size, duration_s)
                    _write_atomic(jpg, data)
                    return "file", jpg
                except tools.ToolMissingError as e:
                    last = e
                    break
                except Exception as e:  # noqa: BLE001 - try the next copy
                    last = e
        if not isinstance(last, tools.ToolMissingError):  # a missing tool is fixable: don't remember it
            try:
                _write_atomic(marker, str(last)[:300].encode("utf-8", "replace"))
            except OSError:
                pass
    return "placeholder", kind_of_ext(existing[0])
