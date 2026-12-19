"""Capture-date resolution for photos/videos. Pure functions, no I/O.

Precedence (SPEC step 3): EXIF DateTimeOriginal -> EXIF CreateDate (digitized) -> QuickTime/Media dates
-> filename -> EXIF ModifyDate -> year folder -> file mtime. Plus the WhatsApp rule.
"""
from __future__ import annotations

import datetime as dt
import re

MIN_YEAR = 1975
WHATSAPP_GAP_DAYS = 30
# tz used to turn UTC QuickTime timestamps into wall-clock time; None = this machine's local zone.
QUICKTIME_TZ: dt.tzinfo | None = None

_FMT = "%Y-%m-%d %H:%M:%S"

# ---- filename patterns -------------------------------------------------------------------------
_NAME_RE = re.compile(
    r"(?<!\d)((?:19|20)\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[-_ T.]?([0-2]\d)[-_.:h]?([0-5]\d)[-_.:m]?([0-5]\d)(?:\d{1,3})?)?(?!\d)"
)
_WA_RE = re.compile(r"^(?:IMG|VID|AUD|PTT|DOC)-(\d{8})-WA\d+", re.I)


def _now() -> dt.datetime:
    return dt.datetime.now()


def _plausible(d: dt.datetime) -> bool:
    return MIN_YEAR <= d.year and d <= _now() + dt.timedelta(days=1)


def filename_date(name: str) -> dt.datetime | None:
    """Date embedded in a camera/phone/app generated file name, or None."""
    for m in _NAME_RE.finditer(name):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh, mi, ss = (int(m.group(i)) if m.group(i) else 0 for i in (4, 5, 6))
        for t in ((hh, mi, ss), (0, 0, 0)):
            try:
                v = dt.datetime(y, mo, d, *t)
            except ValueError:
                continue
            if _plausible(v):
                return v
    return None


# ---- metadata value parsing --------------------------------------------------------------------
_META_RE = re.compile(
    r"^\s*(\d{4})[:\-](\d\d)[:\-](\d\d)(?:[ T](\d\d):(\d\d)(?::(\d\d))?(?:\.\d+)?)?\s*(Z|[+-]\d\d:?\d\d)?\s*$"
)
# Camera clock-reset values (value -> max seconds after the reset instant that still count as "reset")
_RESET = {dt.datetime(1980, 1, 1): 3600, dt.datetime(2000, 1, 1): 60}


def parse_meta_date(v) -> tuple[dt.datetime | None, str | None]:
    """Parse an ExifTool date string. Returns (naive datetime or None, tz suffix or None).
    None for non-strings, '0000:00:00 ...', malformed values, and implausible years."""
    if not isinstance(v, str):
        return None, None
    m = _META_RE.match(v.strip("\x00 "))
    if not m:
        return None, None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    hh, mi, ss = (int(m.group(i) or 0) for i in (4, 5, 6))
    try:
        val = dt.datetime(y, mo, d, hh, mi, ss)
    except ValueError:  # includes year 0000 / month 00
        return None, None
    if not _plausible(val):
        return None, None
    return val, m.group(7)


def _is_reset(d: dt.datetime) -> bool:
    for base, secs in _RESET.items():
        if 0 <= (d - base).total_seconds() < secs:
            return True
    return False


def _exif(meta: dict, tag: str) -> dt.datetime | None:
    d, _ = parse_meta_date(meta.get(tag))
    if d is None or _is_reset(d):
        return None
    return d


def _quicktime(meta: dict, kind: str) -> dt.datetime | None:
    # CreationDate (iPhone) carries a local offset -> wall clock as-is. Others are UTC -> convert.
    tags = ["CreationDate", "MediaCreateDate", "TrackCreateDate"]
    if kind == "video":
        tags.insert(1, "CreateDate")
    for t in tags:
        d, tz = parse_meta_date(meta.get(t))
        if d is None or _is_reset(d):
            continue
        if t == "CreationDate" and tz and tz != "Z":
            return d
        try:
            local = d.replace(tzinfo=dt.timezone.utc).astimezone(QUICKTIME_TZ).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            local = d
        if _plausible(local):
            return local
    return None


def _folder_year(relpath: str) -> int | None:
    parts = relpath.replace("/", "\\").split("\\")[:-1]
    nowy = _now().year
    for seg in reversed(parts):
        if re.fullmatch(r"\d{4}", seg) and MIN_YEAR <= int(seg) <= nowy:
            return int(seg)
    return None


def resolve_capture(meta: dict, relpath: str, name: str, mtime_ns: int, kind: str) -> tuple[str | None, str]:
    """Return (capture time 'YYYY-MM-DD HH:MM:SS' or None, date_source)."""
    meta = meta or {}
    fdate = filename_date(name)

    cand: tuple[dt.datetime, str] | None = None
    d = _exif(meta, "DateTimeOriginal")
    if d:
        cand = (d, "EXIF")
    if not cand:
        d = _exif(meta, "CreateDate") if kind != "video" else None
        if d:
            cand = (d, "EXIF-digitized")
    if not cand:
        d = _quicktime(meta, kind)
        if d:
            cand = (d, "QuickTime")

    # WhatsApp: filename date = receive date; a metadata date well AFTER it means a mis-set clock.
    wa = _WA_RE.match(name)
    if cand and wa:
        try:
            wdate = dt.datetime.strptime(wa.group(1), "%Y%m%d")
        except ValueError:
            wdate = None
        if wdate and _plausible(wdate) and cand[0] - wdate >= dt.timedelta(days=WHATSAPP_GAP_DAYS):
            return wdate.strftime(_FMT), "filename"

    if cand:
        return cand[0].strftime(_FMT), cand[1]
    if fdate:
        return fdate.strftime(_FMT), "filename"
    if kind != "video":
        d = _exif(meta, "ModifyDate")
        if d:
            return d.strftime(_FMT), "EXIF-modified"
    y = _folder_year(relpath)
    if y:
        return f"{y:04d}-01-01 00:00:00", "folder"
    try:
        mt = dt.datetime.fromtimestamp(mtime_ns / 1e9)
        if _plausible(mt):
            return mt.strftime(_FMT), "file-mtime"
    except (OverflowError, OSError, ValueError):
        pass
    return None, "file-mtime"
