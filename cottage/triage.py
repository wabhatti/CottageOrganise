"""Junk triage for photos and videos (Phase M2): signals, a transparent junk score, local face detection.

For every image/video on the enabled locations (the media master included) the `triage` table holds
  source     where the file came from, by path/file name (whatsapp, facebook, x, ..., camera, other)
  score      0-100 = likelihood of junk, from the weighted rule table RULES below (no ML training)
  reasons    JSON list of the human-readable rules that fired (shown in the UI)
  faces      faces found by OpenCV YuNet on the cached 1024 px thumbnail (videos: 3 frames), NULL = not run
  face_area  largest face area / image area
  tags       ',tag,...,' used by the UI tabs (screen, downloaded, nofaces, faces)
Face detection reads each file once (through the thumbnail cache, which it also fills); the score is
recomputed from the catalogue without touching files (`rescore`), so the weights can be tuned any time.

Files are only ever opened for reading. The owner's selection / 'not junk' marks live in
`triage_selection` / `triage_keep` (UiState). Deleting is done by cull plans (cottage/cull.py).
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import thumbs, tools
from .config import Config
from .db import connect, log_error

RULES_VERSION = "rules-1"
FACE_MODEL = "face_detection_yunet_2023mar.onnx"
FACE_VERSION = "yunet-2023mar"
FACE_CONF = 0.8
FACE_MIN_PX = 12              # ignore detections smaller than this (noise on 1024 px thumbnails)
LARGE_FACE = 0.03             # largest face >= 3 % of the picture = portrait / selfie
MAX_PARALLEL = 4              # face detections in parallel (each also renders a thumbnail)
COMMIT_EVERY = 50
PROGRESS_SECS = 5.0
VIDEO_POINTS = (0.10, 0.50, 0.90)
TRIAGE_KINDS = ("image", "video")

# ---------------------------------------------------------------------------------------------- weights
# One table, easy to tune: key -> (points, reason shown in the UI). Positive = more likely junk.
BASE = 30
RULES: dict[str, tuple[int, str]] = {
    "src_whatsapp":   (25, "WhatsApp file (sent / forwarded)"),
    "src_facebook":   (30, "Saved from Facebook / Messenger"),
    "src_x":          (35, "X / Twitter media"),
    "src_social":     (30, "Saved from {source}"),
    "src_screenshot": (45, "Screenshot"),
    "src_downloads":  (35, "Downloaded / YouTube-style name or folder"),
    "camera_meta":    (-40, "Camera make/model: {camera}"),
    "exif_date":      (-10, "EXIF date taken present"),
    "camera_name":    (-10, "Camera-style file name"),
    "no_camera_meta": (10, "No camera metadata"),
    "screen_size":    (20, "Screen-sized picture ({w}x{h})"),
    "tall_ratio":     (10, "Phone-screen shape ({w}x{h})"),
    "tiny":           (25, "Very small (< 400 px)"),
    "gif":            (25, "GIF (animation / meme)"),
    "faces_some":     (-25, "{faces} face(s) found"),
    "face_large":     (-10, "Large face (portrait / selfie)"),
    "faces_none":     (15, "No faces found"),
    "vid_web_res":    (15, "Web video size {w}x{h}, no camera metadata"),
    "vid_title":      (20, "Title-like file name"),
    "vid_long":       (10, "Long video (> 10 min) without camera metadata"),
    "in_master":      (-10, "Filed in the PicsnVids master"),
}

# ---------------------------------------------------------------------------------------------- source rules
_WA_NAME = re.compile(r"^(IMG|VID|AUD|PTT|STK|DOC)-\d{8}-WA\d+", re.I)
_FB_NAME = re.compile(r"^(FB_IMG_|FB_VID_|received_\d)|^\d{5,}_\d{5,}_\d{5,}_[no]\.", re.I)
_TG_NAME = re.compile(r"^(photo|video)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}", re.I)
_SNAP_NAME = re.compile(r"^snapchat-\d+", re.I)
_TIKTOK_NAME = re.compile(r"tiktok|snaptik|ssstik|musically", re.I)
_SCREEN_NAME = re.compile(r"screenshot|screen ?shot|screen_shot|scrnli|capture d.{0,2}[eé]cran|bildschirmfoto", re.I)
_DL_NAME = re.compile(
    r"yt-?dlp|vidpk|\byify\b|\byts\b|y2mate|savefrom|ssyoutube|x2convert|keepvid|videoder|snaptube|"
    r"\[[A-Za-z0-9_-]{11}\]|- youtube|\b(240|360|480|720|1080|2160)p\b|x264|x265|h264|webrip|web-dl|"
    r"bluray|brrip|hdrip|dvdrip", re.I)
_X_NAME = re.compile(r"^[A-Za-z0-9_-]{15}\.(jpe?g|png|gif|mp4)$")
_CAMERA_NAME = re.compile(
    r"^(IMG_\d{4}|IMG_\d{8}_\d{6}|IMG\d{8}|DSC[_N]?\d{4}|DSCF\d{4}|DSC\d{5}|P\d{7}|PXL_\d{8}|\d{8}_\d{6}|"
    r"VID_\d{8}_\d{6}|VID\d{8}|MVI_\d{4}|MOV_\d{4}|GOPR\d{4}|GH\d{6}|GX\d{6}|DJI_\d{4}|SAM_\d{4}|CIMG\d{4}|"
    r"PANO_\d{8}|\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}|WP_\d{8}|IMAG\d{4}|DCIM)", re.I)
_SOCIAL_DIRS = (("whatsapp", "whatsapp"), ("facebook", "facebook"), ("messenger", "facebook"),
                ("instagram", "instagram"), ("telegram", "telegram"), ("tiktok", "tiktok"),
                ("snapchat", "snapchat"))
SOCIAL_OTHER = ("instagram", "telegram", "tiktok", "snapchat")
SOURCES = ("whatsapp", "facebook", "x", *SOCIAL_OTHER, "screenshot", "downloads", "camera", "other")

# exact screen sizes (either orientation) of common phones and monitors
SCREEN_SIZES = {tuple(sorted(s)) for s in [
    (1080, 1920), (1080, 2340), (1080, 2400), (1080, 2280), (1080, 2160), (1080, 2220), (1170, 2532),
    (1179, 2556), (1284, 2778), (1290, 2796), (1125, 2436), (1242, 2688), (828, 1792), (750, 1334),
    (640, 1136), (640, 960), (1242, 2208), (1440, 3200), (1440, 3040), (1440, 2960), (1440, 3120),
    (720, 1280), (720, 1520), (720, 1600), (1366, 768), (1920, 1080), (2560, 1440), (1440, 900),
    (1280, 800), (1536, 864), (1600, 900), (3840, 2160), (2880, 1800), (1280, 1024), (1024, 768),
    (1680, 1050), (1920, 1200), (2560, 1600), (2732, 2048), (2048, 1536), (2224, 1668), (2388, 1668)]}
WEB_VIDEO_SIZES = {tuple(sorted(s)) for s in [
    (426, 240), (640, 360), (854, 480), (848, 480), (1280, 720), (480, 360), (480, 270), (320, 240),
    (256, 144), (960, 540), (640, 352), (480, 852), (576, 1024), (720, 1280), (540, 960)]}


def source_of(relpath: str, name: str, camera: bool = False) -> str:
    """Where a photo/video came from, by its file name and folders."""
    n = name
    if _WA_NAME.match(n):
        return "whatsapp"
    if _FB_NAME.search(n):
        return "facebook"
    if _TG_NAME.match(n):
        return "telegram"
    if _SNAP_NAME.match(n):
        return "snapchat"
    if _TIKTOK_NAME.search(n):
        return "tiktok"
    if _SCREEN_NAME.search(n):
        return "screenshot"
    if _DL_NAME.search(n):
        return "downloads"
    dirs = [d.lower() for d in relpath.split("\\")[:-1]]
    for d in dirs:
        for key, src in _SOCIAL_DIRS:
            if key in d:
                return src
        if d in ("twitter", "x"):
            return "x"
        if d in ("screenshots", "screen shots", "screenshot"):
            return "screenshot"
        if d == "downloads" or d.startswith("youtube") or d in ("videoder", "snaptube"):
            return "downloads"
    if _X_NAME.match(n):
        stem = n.rsplit(".", 1)[0]
        if re.search(r"[A-Z]", stem) and re.search(r"[a-z]", stem) and re.search(r"\d", stem):
            return "x"
    if camera:
        return "camera"
    return "other"


def _title_like(name: str) -> bool:
    stem = os.path.splitext(name)[0]
    if _CAMERA_NAME.match(name) or len(stem) < 25:
        return False
    words = re.findall(r"[A-Za-z]{2,}", stem)
    return len(words) >= 4


# ---------------------------------------------------------------------------------------------- signals + score
def signals(cfg: Config | None, f: dict, m: dict | None) -> dict:
    """Signals of one file from its catalogue row `f` (files) and `m` (media, may be None). No file access."""
    m = m or {}
    make, model = (m.get("make") or "").strip(), (m.get("model") or "").strip()
    camera = bool(make or model)
    w, h = m.get("width") or 0, m.get("height") or 0
    name = f["name"]
    ext = (f.get("ext") or os.path.splitext(name)[1]).lower()
    return {
        "v": RULES_VERSION,
        "kind": f["kind"],
        "source": source_of(f["relpath"], name, camera),
        "camera": (make + " " + model).strip() if camera else "",
        "has_meta": bool(m),
        "exif_date": (m.get("date_source") or "") in ("EXIF", "EXIF-digitized"),
        "camera_name": bool(_CAMERA_NAME.match(name)),
        "w": int(w or 0), "h": int(h or 0),
        "gif": ext == ".gif",
        "duration": float(m.get("duration_s") or 0.0),
        "title": _title_like(name),
        "in_master": bool(cfg is not None and cfg.in_media_master(f["location"], f["relpath"])),
    }


def score(sig: dict, faces: int | None = None, face_area: float | None = None) -> tuple[int, list[str], str]:
    """(score 0-100, reasons, tags) from the signals and the face result (None = not detected)."""
    fired: list[str] = []
    src, kind, cam = sig["source"], sig["kind"], bool(sig["camera"])
    w, h = sig["w"], sig["h"]
    tags = {src}
    if src in ("whatsapp", "facebook", "x", "screenshot", "downloads"):
        fired.append("src_" + src)
    elif src in SOCIAL_OTHER:
        fired.append("src_social")
    if cam:
        fired.append("camera_meta")
    if sig["exif_date"]:
        fired.append("exif_date")
    if sig["camera_name"] and src in ("camera", "other"):
        fired.append("camera_name")
    if kind == "image":
        if sig["has_meta"] and not cam and not sig["exif_date"]:
            fired.append("no_camera_meta")
        if sig["gif"]:
            fired.append("gif")
        if w and h and not cam:
            if tuple(sorted((w, h))) in SCREEN_SIZES:
                fired.append("screen_size")
                tags.add("screen")
            elif max(w, h) / max(1, min(w, h)) >= 1.9:
                fired.append("tall_ratio")
                tags.add("screen")
        if w and h and max(w, h) < 400:
            fired.append("tiny")
    if src == "screenshot":
        tags.add("screen")
    if kind == "video" and not cam:
        if w and h and tuple(sorted((w, h))) in WEB_VIDEO_SIZES:
            fired.append("vid_web_res")
        if sig["title"]:
            fired.append("vid_title")
        if sig["duration"] > 600:
            fired.append("vid_long")
        if src == "downloads" or "vid_web_res" in fired or "vid_title" in fired:
            tags.add("downloaded")
    if faces is not None:
        if faces > 0:
            fired.append("faces_some")
            tags.add("faces")
            if (face_area or 0) >= LARGE_FACE:
                fired.append("face_large")
        else:
            fired.append("faces_none")
            tags.add("nofaces")
    if sig["in_master"]:
        fired.append("in_master")
    total = BASE + sum(RULES[k][0] for k in fired)
    fmt = {"source": src.capitalize(), "camera": sig["camera"], "w": w, "h": h, "faces": faces}
    # strongest reasons first
    fired.sort(key=lambda k: -abs(RULES[k][0]))
    reasons = [("+" if RULES[k][0] > 0 else "") + f"{RULES[k][0]} " + RULES[k][1].format(**fmt) for k in fired]
    return max(0, min(100, total)), reasons, "," + ",".join(sorted(tags)) + ","


# ---------------------------------------------------------------------------------------------- faces
_tl = threading.local()


def face_model_path() -> Path | None:
    p = tools.TOOLS_DIR / "models" / FACE_MODEL
    return p if p.is_file() else None


def faces_available() -> bool:
    if face_model_path() is None:
        return False
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


def _detector():
    det = getattr(_tl, "det", None)
    if det is None:
        import cv2
        try:
            cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
        except Exception:  # noqa: BLE001 - only quiets a backend warning
            pass
        det = cv2.FaceDetectorYN.create(str(face_model_path()), "", (320, 320), FACE_CONF, 0.3, 5000)
        _tl.det = det
    return det


def detect_faces(jpeg: bytes) -> tuple[int, float]:
    """(faces with confidence >= FACE_CONF, largest face area / picture area) for an encoded image."""
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("cannot decode image")
    hh, ww = img.shape[:2]
    det = _detector()
    det.setInputSize((ww, hh))
    _, found = det.detect(img)
    if found is None:
        return 0, 0.0
    n, best = 0, 0.0
    for row in found:
        fw, fh, conf = float(row[2]), float(row[3]), float(row[-1])
        if conf < FACE_CONF or fw < FACE_MIN_PX or fh < FACE_MIN_PX:
            continue
        n += 1
        best = max(best, (fw * fh) / float(ww * hh))
    return n, round(min(best, 1.0), 4)


def _thumb_paths(troot: Path, f: dict, size: int) -> Path:
    h = f.get("full_hash")
    if h and f.get("hashed_mtime_ns") == f["mtime_ns"] and thumbs.HASH_RE.match(h):
        return thumbs.thumb_path(h, size, troot)
    return thumbs.file_thumb_path(troot, f["id"], size, f["mtime_ns"])


def _small_from(troot: Path, f: dict, jpeg: bytes) -> None:
    """Also cache the 256 px grid thumbnail (cheap: from the 1024 px one), so the Triage page is fast."""
    p = _thumb_paths(troot, f, 256)
    if p.is_file():
        return
    try:
        from PIL import Image
        with Image.open(io.BytesIO(jpeg)) as im:
            im.load()
            thumbs._write_atomic(p, thumbs._to_jpeg(im, 256))
    except Exception:  # noqa: BLE001 - the page renders it on demand instead
        pass


def analyse_faces(cfg: Config, troot: Path, f: dict, duration: float | None) -> tuple[str, int | None, float | None, str]:
    """Worker: ('ok'|'nopreview'|'offline', faces, face_area, message). Reads the file (once) via thumbnails."""
    path = cfg.locations[f["location"]].full_path(f["relpath"])
    if not thumbs.source_exists(path):
        return "offline", None, None, "file not reachable (offline share or missing)"
    if f["kind"] == "video":
        return _video_faces(troot, f, path, duration)
    jpg = _thumb_paths(troot, f, 1024)
    try:
        what, val = thumbs.get_thumb(jpg, [path], 1024, None)
    except tools.ToolMissingError as e:
        what, val = "placeholder", str(e)
    if what != "file":
        return "nopreview", None, None, "no preview could be made"
    data = Path(val).read_bytes()
    _small_from(troot, f, data)
    n, area = detect_faces(data)
    return "ok", n, area, ""


def _video_faces(troot: Path, f: dict, path: str, duration: float | None):
    d = float(duration or 0)
    points = [max(0.0, p * d) for p in VIDEO_POINTS] if d > 0 else [1.0, 5.0, 15.0]
    src = path if len(path) < 250 else thumbs.long_path(path)
    best_n, best_a, frames, first = 0, 0.0, 0, b""
    for t in points:
        try:
            with thumbs._sem:
                data = thumbs._ffmpeg_frame(src, 1024, t)
        except tools.ToolMissingError:
            return "nopreview", None, None, "ffmpeg missing"
        except Exception:  # noqa: BLE001 - e.g. timeout: try the next point
            continue
        if len(data) <= 100:
            continue
        frames += 1
        if not first or thumbs._luma(data) > thumbs._luma(first):
            first = data
        try:
            n, a = detect_faces(data)
        except ValueError:
            continue
        best_n, best_a = max(best_n, n), max(best_a, a)
    if not frames:
        return "nopreview", None, None, "no video frame could be read"
    big = _thumb_paths(troot, f, 1024)
    if not big.is_file():
        try:
            thumbs._write_atomic(big, first)
        except OSError:
            pass
    _small_from(troot, f, first)
    return "ok", best_n, best_a, ""


# ---------------------------------------------------------------------------------------------- the job
_COLS = ("f.id, f.location, f.relpath, f.name, f.ext, f.kind, f.size, f.mtime_ns, f.full_hash, f.hashed_mtime_ns, "
         "m.make, m.model, m.width, m.height, m.duration_s, m.date_source, m.file_id AS m_id")


def _scope(cfg: Config, location_names: list[str] | None, kinds: list[str] | None) -> tuple[list[str], list[str]]:
    locs = [l.name for l in cfg.select(location_names)]
    ks = [k for k in (kinds or TRIAGE_KINDS) if k in TRIAGE_KINDS]
    return locs, ks


def _bundles(cfg: Config, con: sqlite3.Connection) -> set[tuple[str, str]]:
    from .plan import bundle_dirs
    return bundle_dirs(cfg, con)


def _in_bundle(cfg: Config, bundles: set, loc: str, rel: str) -> bool:
    parent = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
    return (loc, parent) in bundles or cfg.in_bundle_path(rel)


def _media_of(r) -> dict | None:
    if r["m_id"] is None:
        return None
    return {"make": r["make"], "model": r["model"], "width": r["width"], "height": r["height"],
            "duration_s": r["duration_s"], "date_source": r["date_source"]}


_UPSERT_FACES = """
INSERT INTO triage(file_id, source, score, faces, face_area, reasons, model_version, at, size, mtime_ns, tags, sig_json)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(file_id) DO UPDATE SET source=excluded.source, score=excluded.score, faces=excluded.faces,
  face_area=excluded.face_area, reasons=excluded.reasons, model_version=excluded.model_version, at=excluded.at,
  size=excluded.size, mtime_ns=excluded.mtime_ns, tags=excluded.tags, sig_json=excluded.sig_json
"""
_UPSERT_SCORE = """
INSERT INTO triage(file_id, source, score, reasons, at, tags, sig_json) VALUES (?,?,?,?,?,?,?)
ON CONFLICT(file_id) DO UPDATE SET source=excluded.source, score=excluded.score, reasons=excluded.reasons,
  at=excluded.at, tags=excluded.tags, sig_json=excluded.sig_json
"""


def run_triage(cfg: Config, con: sqlite3.Connection, location_names: list[str] | None = None,
               kinds: list[str] | None = None, limit: int | None = None,
               cancel: threading.Event | None = None, faces: bool | None = None) -> dict:
    """Detect faces where needed (resumable: files already done are skipped unless they changed), then
    rescore every file in scope from the catalogue. Returns counts."""
    locs, ks = _scope(cfg, location_names, kinds)
    use_faces = faces_available() if faces is None else (faces and faces_available())
    if faces is False:
        print("[triage] face detection skipped on request; scoring from names and metadata only")
    elif not use_faces:
        print(f"[triage] face detection off: model {FACE_MODEL} or OpenCV missing "
              f"(run scripts\\get_tools.ps1 and pip install opencv-python-headless); scoring without faces")
    out = {"faces_done": 0, "offline": 0, "nopreview": 0, "scored": 0, "cancelled": False}
    if not locs or not ks:
        print("[triage] nothing to do")
        return out
    bundles = _bundles(cfg, con)
    troot = thumbs.thumbs_root(cfg)
    if use_faces:
        out.update(_faces_pass(cfg, con, locs, ks, bundles, troot, limit, cancel))
    if cancel is not None and cancel.is_set():
        out["cancelled"] = True
        print("[triage] cancelled: run it again to continue")
        return out
    out["scored"] = rescore(cfg, con, locs, ks, bundles)
    print(f"[triage] done: {out['faces_done']:,} files checked for faces, {out['offline']:,} offline/missing "
          f"(skipped), {out['nopreview']:,} without preview, {out['scored']:,} files scored")
    return out


def _faces_pass(cfg, con, locs, ks, bundles, troot, limit, cancel) -> dict:
    q = (f"SELECT {_COLS}, t.score AS t_score FROM files f LEFT JOIN media m ON m.file_id=f.id "
         "LEFT JOIN triage t ON t.file_id=f.id "
         f"WHERE f.missing=0 AND f.size>0 AND f.location IN ({','.join('?' * len(locs))}) "
         f"AND f.kind IN ({','.join('?' * len(ks))}) "
         "AND (t.file_id IS NULL OR t.model_version IS NOT ? OR t.size IS NOT f.size OR t.mtime_ns IS NOT f.mtime_ns) "
         "ORDER BY f.location, f.relpath")
    todo = [r for r in con.execute(q, locs + ks + [FACE_VERSION])
            if not _in_bundle(cfg, bundles, r["location"], r["relpath"])]
    if limit is not None:
        todo = todo[:max(0, int(limit))]
    total = len(todo)
    print(f"[triage] {total:,} photos/videos need face detection", flush=True)
    res = {"faces_done": 0, "offline": 0, "nopreview": 0}
    if not total:
        return res
    pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix="triage")
    inflight: dict = {}
    it = iter(todo)
    done = since = 0
    t0 = last = time.monotonic()

    def write(r, fut) -> None:
        nonlocal since
        try:
            status, n, area, msg = fut.result()
        except Exception as e:  # noqa: BLE001 - one bad file never stops the job
            status, n, area, msg = "nopreview", None, None, f"{type(e).__name__}: {e}"
        if status == "offline":
            res["offline"] += 1
            log_error(con, None, r["location"], r["relpath"], "triage", msg)
            return
        if status == "nopreview":
            res["nopreview"] += 1
        else:
            res["faces_done"] += 1
        sig = signals(cfg, dict(r), _media_of(r))
        sc, reasons, tags = score(sig, n, area)
        if status == "nopreview":
            reasons = reasons + [f"faces not checked: {msg}"]
        con.execute(_UPSERT_FACES, (r["id"], sig["source"], sc, n, area, json.dumps(reasons), FACE_VERSION,
                                    time.time(), r["size"], r["mtime_ns"], tags, json.dumps(sig)))
        since += 1

    try:
        while True:
            stopping = cancel is not None and cancel.is_set()
            while len(inflight) < MAX_PARALLEL * 2 and not stopping:
                r = next(it, None)
                if r is None:
                    break
                inflight[pool.submit(analyse_faces, cfg, troot, dict(r), r["duration_s"])] = r
            if not inflight:
                break
            finished, _ = wait(inflight, timeout=1, return_when=FIRST_COMPLETED)
            for fut in finished:
                write(inflight.pop(fut), fut)
                done += 1
            if since >= COMMIT_EVERY:
                con.commit()
                since = 0
            now = time.monotonic()
            if now - last >= PROGRESS_SECS:
                rate = done / max(now - t0, 1e-9)
                print(f"[triage] {done:,}/{total:,} files ({rate:.1f}/s), {res['offline']:,} offline, "
                      f"{res['nopreview']:,} without preview", flush=True)
                last = now
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        for fut, r in list(inflight.items()):
            if fut.done() and not fut.cancelled():
                write(r, fut)
        con.commit()
    print(f"[triage] face detection: {done:,}/{total:,} files", flush=True)
    return res


def rescore(cfg: Config, con: sqlite3.Connection, locs: list[str] | None = None, ks: list[str] | None = None,
            bundles: set | None = None) -> int:
    """Recompute source/score/reasons/tags for every file in scope from files + media + stored faces.
    No file access. Faces stored for an older size/mtime of a file are ignored."""
    locs, ks = _scope(cfg, locs, ks)
    if bundles is None:
        bundles = _bundles(cfg, con)
    q = (f"SELECT {_COLS}, t.faces, t.face_area, t.size AS t_size, t.mtime_ns AS t_mtime, t.file_id AS t_id "
         "FROM files f LEFT JOIN media m ON m.file_id=f.id LEFT JOIN triage t ON t.file_id=f.id "
         f"WHERE f.missing=0 AND f.size>0 AND f.location IN ({','.join('?' * len(locs))}) "
         f"AND f.kind IN ({','.join('?' * len(ks))})")
    batch, n, now = [], 0, time.time()
    for r in con.execute(q, locs + ks).fetchall():
        if _in_bundle(cfg, bundles, r["location"], r["relpath"]):
            continue
        fresh = r["t_id"] is not None and r["t_size"] == r["size"] and r["t_mtime"] == r["mtime_ns"]
        nf, area = (r["faces"], r["face_area"]) if fresh else (None, None)
        sig = signals(cfg, dict(r), _media_of(r))
        sc, reasons, tags = score(sig, nf, area)
        batch.append((r["id"], sig["source"], sc, json.dumps(reasons), now, tags, json.dumps(sig)))
        n += 1
        if len(batch) >= 5000:
            con.executemany(_UPSERT_SCORE, batch)
            con.commit()
            batch.clear()
    if batch:
        con.executemany(_UPSERT_SCORE, batch)
    con.commit()
    return n


# ---------------------------------------------------------------------------------------------- owner's marks
class UiState:
    """The Triage page's own small writer: the draft selection (`triage_selection`) and 'not junk' marks
    (`triage_keep`). These tables are UI state, not catalogue data; nothing else is written here."""

    def __init__(self, db_path: str):
        self.con = connect(db_path)
        self.lock = threading.Lock()

    def close(self) -> None:
        with self.lock:
            self.con.close()

    def _many(self, sql: str, ids) -> int:
        rows = [(int(i),) for i in ids]
        with self.lock:
            cur = self.con.executemany(sql, rows)
            self.con.commit()
            return cur.rowcount

    def select(self, ids) -> None:
        now = time.time()
        rows = [(int(i), now) for i in ids]
        with self.lock:
            self.con.executemany("INSERT OR IGNORE INTO triage_selection(file_id, added) VALUES (?,?)", rows)
            self.con.commit()

    def unselect(self, ids) -> None:
        self._many("DELETE FROM triage_selection WHERE file_id=?", ids)

    def toggle(self, ids) -> None:
        ids = [int(i) for i in ids]
        with self.lock:
            on = {r[0] for r in self.con.execute(
                f"SELECT file_id FROM triage_selection WHERE file_id IN ({','.join('?' * len(ids))})", ids)} if ids else set()
            now = time.time()
            self.con.executemany("DELETE FROM triage_selection WHERE file_id=?", [(i,) for i in ids if i in on])
            self.con.executemany("INSERT OR IGNORE INTO triage_selection(file_id, added) VALUES (?,?)",
                                 [(i, now) for i in ids if i not in on])
            self.con.commit()

    def clear(self) -> None:
        with self.lock:
            self.con.execute("DELETE FROM triage_selection")
            self.con.commit()

    def keep(self, ids) -> None:
        now = time.time()
        rows = [(int(i), now) for i in ids]
        with self.lock:
            self.con.executemany("INSERT OR IGNORE INTO triage_keep(file_id, at) VALUES (?,?)", rows)
            self.con.executemany("DELETE FROM triage_selection WHERE file_id=?", [(r[0],) for r in rows])
            self.con.commit()

    def unkeep(self, ids) -> None:
        self._many("DELETE FROM triage_keep WHERE file_id=?", ids)
