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


@dataclass
class Location:
    name: str
    root: str
    role: str
    exclude: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    media_reference: bool = False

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
        self.locations: dict[str, Location] = {}
        for loc in raw.get("location", []):
            if loc["role"] not in ROLES:
                raise ValueError(f"bad role {loc['role']!r} for {loc['name']}")
            L = Location(
                name=loc["name"], root=loc["root"], role=loc["role"],
                exclude=[p.lower() for p in loc.get("exclude", [])],
                protected_paths=[p.lower().strip("\\") for p in loc.get("protected_paths", [])],
                media_reference=bool(loc.get("media_reference", False)),
            )
            self.locations[L.name] = L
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

    def role_of(self, location: str, relpath: str) -> str:
        loc = self.locations[location]
        if loc.role == "target" and loc.protected_paths:
            r = relpath.lower()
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
