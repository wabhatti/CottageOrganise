"""Configuration loading and location/kind/role helpers. Shared contract — change with care."""
from __future__ import annotations

import fnmatch
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "cottage.toml"

ROLES = ("reference", "target", "protected")
# Roles returned by Config.role_of. For media kinds (see [media]) every enabled location is "target" except
# the media master folder ("media_master") and protected paths; "absent" = unknown or disabled location.
MEDIA_MASTER = "media_master"
ABSENT = "absent"


@dataclass
class Location:
    name: str
    root: str
    role: str
    exclude: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    media_reference: bool = False
    # enabled = false: the location is ignored everywhere (not in Config.locations; its catalogue rows are
    # treated as absent by plan, hash, triage...)
    enabled: bool = True

    def full_path(self, relpath: str) -> str:
        root = self.root.rstrip("\\/")
        return root + "\\" + relpath if relpath else root + "\\"


def long_path(path: str) -> str:
    """Return a Windows extended-length path (\\\\?\\ or \\\\?\\UNC\\) for file operations."""
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


class Config:
    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path else DEFAULT_CONFIG
        with open(self.path, "rb") as f:
            raw = tomllib.load(f)
        s = raw.get("settings", {})
        self.db_path = str((PROJECT_ROOT / s.get("db", "data/catalogue.db")).resolve())
        self.data_dir = str(Path(self.db_path).parent)
        self.threads_per_root = int(s.get("threads_per_root", 4))
        self.partial_bytes = int(s.get("partial_bytes", 65536))
        # days a plan's quarantine must age before `purge` (Empty quarantine) may delete it
        self.quarantine_days = max(0, int(s.get("quarantine_days", 7)))
        self.prefer_path_patterns = [p.lower() for p in s.get("prefer_path_patterns", [])]
        # optional override of plan.DEFAULT_BUNDLE_EXTS (folders holding these are never quarantined from)
        self.bundle_exts = [e.lower() for e in s.get("bundle_exts", [])]
        # relpath globs for software / help trees: target copies under them are never quarantined
        self.bundle_paths = [p.lower() for p in s.get("bundle_paths", [])]
        # accepted at top level or inside [settings]
        self.exclude = [p.lower() for p in raw.get("exclude", s.get("exclude", []))]
        self.exclude_files = [p.lower() for p in raw.get("exclude_files", s.get("exclude_files", []))]
        self.locations: dict[str, Location] = {}      # enabled locations only
        self.all_locations: dict[str, Location] = {}  # including disabled ones (enabled = false)
        for loc in raw.get("location", []):
            if loc["role"] not in ROLES:
                raise ValueError(f"bad role {loc['role']!r} for {loc['name']}")
            L = Location(
                name=loc["name"], root=loc["root"], role=loc["role"],
                exclude=[p.lower() for p in loc.get("exclude", [])],
                protected_paths=[p.lower().strip("\\") for p in loc.get("protected_paths", [])],
                media_reference=bool(loc.get("media_reference", False)),
                enabled=bool(loc.get("enabled", True)),
            )
            self.all_locations[L.name] = L
            if L.enabled:
                self.locations[L.name] = L
        # [media]: photo/video role model. master = the single folder that holds the filed photos/videos.
        m = raw.get("media", {}) or {}
        self.media_kinds: tuple[str, ...] = tuple(k.lower() for k in m.get("kinds", ["image", "video"])) if m else ()
        self.media_master: tuple[str, str] | None = None  # (location name, relpath prefix lower-case, no slashes)
        self.media_master_path = ""  # the master relpath as written in the config
        mm = m.get("master")
        if mm:
            mloc, mpath = mm.get("location"), str(mm.get("path", "")).replace("/", "\\").strip("\\")
            if mloc not in self.all_locations:
                raise ValueError(f"[media] master location {mloc!r} is not a configured location")
            if not mpath:
                raise ValueError("[media] master path must name a folder inside the location")
            if mloc in self.locations:  # a disabled master location means: no master
                self.media_master = (mloc, mpath.lower())
                self.media_master_path = mpath
        kinds = raw.get("kinds", {})
        self._ext_kind: dict[str, str] = {}
        for kind, exts in kinds.items():
            if isinstance(exts, list) and kind not in ("sim_result_regex", "sim_result_dirs"):
                for e in exts:
                    self._ext_kind[e.lower()] = kind
        self._sim_regex = [re.compile(r, re.I) for r in kinds.get("sim_result_regex", [])]
        self._sim_dirs = {d.lower() for d in kinds.get("sim_result_dirs", [])}

    # ---- selection helpers -------------------------------------------------
    def select(self, names: list[str] | None) -> list[Location]:
        if not names:
            return list(self.locations.values())
        off = [n for n in names if n in self.all_locations and n not in self.locations]
        if off:
            raise KeyError(f"location(s) disabled in the config: {', '.join(off)}")
        missing = [n for n in names if n not in self.locations]
        if missing:
            raise KeyError(f"unknown location(s): {', '.join(missing)}")
        return [self.locations[n] for n in names]

    def is_excluded_dir(self, loc: Location, dir_name: str, dir_relpath: str) -> bool:
        """True if a directory (name, relpath from location root) must not be walked."""
        n, r = dir_name.lower(), dir_relpath.lower()
        for pat in self.exclude + loc.exclude:
            if "\\" in pat:
                if fnmatch.fnmatch(r, pat) or r == pat:
                    return True
            elif fnmatch.fnmatch(n, pat):
                return True
        return False

    def is_excluded_file(self, file_name: str) -> bool:
        n = file_name.lower()
        return any(fnmatch.fnmatch(n, p) for p in self.exclude_files)

    def kind_of(self, relpath: str, ext: str) -> str:
        ext = ext.lower()
        if any(part.lower() in self._sim_dirs for part in relpath.split("\\")[:-1]):
            return "sim_result"
        k = self._ext_kind.get(ext)
        if k:
            return k
        if any(r.match(ext) for r in self._sim_regex):
            return "sim_result"
        return "other"

    def is_media(self, kind: str | None) -> bool:
        return kind is not None and kind in self.media_kinds

    def in_media_master(self, location: str, relpath: str) -> bool:
        if self.media_master is None or location != self.media_master[0]:
            return False
        r, p = relpath.lower(), self.media_master[1]
        return r == p or r.startswith(p + "\\")

    def media_master_root(self) -> str | None:
        """Full path of the master folder (None when no [media] master is configured)."""
        if self.media_master is None:
            return None
        return self.locations[self.media_master[0]].full_path(self.media_master_path)

    def role_of(self, location: str, relpath: str, kind: str | None = None) -> str:
        """Role of one file. `kind` matters only for media kinds when a [media] section exists:
        media_master inside the master folder, protected under protected_paths (or a protected location),
        else target on every enabled location. Unknown/disabled location -> 'absent'."""
        loc = self.locations.get(location)
        if loc is None:
            return ABSENT
        r = relpath.lower()
        in_master = self.in_media_master(location, relpath)
        if self.media_kinds and kind in self.media_kinds:
            if in_master:
                return MEDIA_MASTER
            if loc.role == "protected":
                return "protected"
            for p in loc.protected_paths:
                if r == p or r.startswith(p + "\\"):
                    return "protected"
            return "target"
        if in_master:
            # Anything else inside the master folder (sidecars, unlisted extensions such as .jfif, kind None)
            # stays protected, as it was under the old protected_paths entry the master replaced.
            return "protected"
        if loc.role == "target" and loc.protected_paths:
            for p in loc.protected_paths:
                if r == p or r.startswith(p + "\\"):
                    return "protected"
        return loc.role

    def in_bundle_path(self, relpath: str) -> bool:
        r = relpath.lower()
        return any(fnmatch.fnmatch(r, p) for p in self.bundle_paths)

    def prefers_path(self, relpath: str) -> bool:
        r = "\\" + relpath.lower()
        return any(fnmatch.fnmatch(r, p) for p in self.prefer_path_patterns)
