"""Scanner handling of cloud-sync folders (Qsync, OneDrive) and online-only placeholders."""
from types import SimpleNamespace

from cottage import scan


def _st(attrs=0, tag=0, size=10):
    return SimpleNamespace(st_file_attributes=attrs, st_reparse_tag=tag, st_size=size,
                           st_mtime_ns=1_600_000_000_000_000_000, st_ctime_ns=1_600_000_000_000_000_000)


def test_cloud_tags():
    assert scan.is_cloud_tag(0x9000001A)          # IO_REPARSE_TAG_CLOUD
    assert scan.is_cloud_tag(0x9000701A)          # CLOUD_7 (seen on the Qsync mirror)
    assert scan.is_cloud_tag(0x9000F01A)          # CLOUD_F
    assert not scan.is_cloud_tag(0xA0000003)      # mount point / junction
    assert not scan.is_cloud_tag(0xA000000C)      # symlink
    assert not scan.is_cloud_tag(0x8000001B)      # AppExecLink


def test_walkable_dir():
    rp = scan.FILE_ATTRIBUTE_REPARSE_POINT
    assert scan._walkable_dir(_st(0x10))
    assert scan._walkable_dir(_st(0x80431 | rp, 0x9000701A))
    assert not scan._walkable_dir(_st(0x10 | rp, 0xA0000003))
    assert not scan._walkable_dir(_st(0x10 | rp, 0xA000000C))


class _Entry:
    def __init__(self, name, st, is_dir=False):
        self.name, self._st, self._dir = name, st, is_dir

    def is_dir(self, follow_symlinks=True):
        return self._dir

    def is_file(self, follow_symlinks=True):
        return not self._dir

    def stat(self, follow_symlinks=True):
        return self._st


class _It(list):
    def __enter__(self):
        return iter(self)

    def __exit__(self, *a):
        return False


def test_read_dir_cloud(monkeypatch):
    rp = scan.FILE_ATTRIBUTE_REPARSE_POINT
    entries = [
        _Entry("local.jpg", _st(0x20 | rp, 0x9000701A)),                       # hydrated placeholder
        _Entry("online.jpg", _st(0x20 | rp | 0x400000, 0x9000701A)),           # recall on data access
        _Entry("offline.mp4", _st(0x20 | 0x1000)),                             # offline
        _Entry("Synced", _st(0x10 | rp, 0x9000701A), is_dir=True),
        _Entry("Junction", _st(0x10 | rp, 0xA0000003), is_dir=True),
    ]
    it = _It(entries)
    monkeypatch.setattr(scan.os, "scandir", lambda p: _ScandirCtx(it))
    cfg = SimpleNamespace(is_excluded_dir=lambda loc, n, c: False, is_excluded_file=lambda n: False,
                          kind_of=lambda c, e: "image")
    loc = SimpleNamespace(full_path=lambda rel: "X:\\" + rel)
    rows, subdirs, errs = scan._read_dir(cfg, loc, "")
    assert [r[0] for r in rows] == ["local.jpg"]
    assert subdirs == ["Synced"]
    assert sorted(e[0] for e in errs) == ["offline.mp4", "online.jpg"]


class _ScandirCtx:
    def __init__(self, items):
        self._it = iter(items)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._it)
