import os
import time

import pytest

from cottage.config import Config, long_path
from cottage.db import connect
from cottage.hashing import full_hash, partial_hash, run_hash
from cottage.scan import run_scan, status

A = b"x" * 100
DIFF = b"x" * 50 + b"y" + b"x" * 49  # same size, same first/last 16 bytes, different middle


def write(path, data: bytes) -> None:
    os.makedirs(long_path(os.path.dirname(str(path))), exist_ok=True)
    with open(long_path(str(path)), "wb") as f:
        f.write(data)


@pytest.fixture
def env(tmp_path):
    ref, tgt = tmp_path / "ref", tmp_path / "tgt"
    write(ref / "a.jpg", A)
    write(ref / "only1.bin", b"onlyref-" * 20)
    write(ref / "only2.bin", b"onlyref-" * 20)
    write(ref / "b.dat", b"B" * 77)
    write(ref / "deep_ref.bin", b"deep" * 30)
    write(tgt / "copy_of_a.jpg", A)
    write(tgt / "diff.jpg", DIFF)
    write(tgt / "skipme" / "x.jpg", A)
    write(tgt / "zero1.txt", b"")
    write(tgt / "zero2.txt", b"")
    write(tgt / "keep" / "b.dat", b"B" * 77)  # protected copy of a reference file
    deep = tgt
    for _ in range(30):
        deep = deep / ("d" * 10)
    assert len(str(deep)) > 260
    write(deep / "deep.bin", b"deep" * 30)
    toml = f"""
exclude = ["skipme"]
exclude_files = ["*.tmp"]

[settings]
threads_per_root = 2
partial_bytes = 16

[[location]]
name = "REF"
root = '{ref}'
role = "reference"

[[location]]
name = "TGT"
root = '{tgt}'
role = "target"
protected_paths = ["keep"]

[kinds]
image = [".jpg"]
"""
    p = tmp_path / "t.toml"
    p.write_text(toml)
    cfg = Config(p)
    con = connect(str(tmp_path / "db" / "c.db"))
    return cfg, con, ref, tgt


def row(con, loc, rel):
    return con.execute("SELECT * FROM files WHERE location=? AND relpath=?", (loc, rel)).fetchone()


def test_scan_rows(env):
    cfg, con, ref, tgt = env
    run_scan(cfg, con, None)
    rels = {r["relpath"] for r in con.execute("SELECT relpath FROM files WHERE location='TGT'")}
    assert "copy_of_a.jpg" in rels and "keep\\b.dat" in rels
    assert not any(r.startswith("skipme") for r in rels)
    assert not any(r.startswith("\\\\?\\") for r in rels)
    deep = [r for r in rels if r.endswith("deep.bin")]
    assert len(deep) == 1 and len(deep[0]) > 260 - len(str(tgt))
    r = row(con, "TGT", "copy_of_a.jpg")
    assert r["size"] == 100 and r["kind"] == "image" and r["ext"] == ".jpg" and r["missing"] == 0
    assert row(con, "REF", "only1.bin")["kind"] == "other"
    s = con.execute("SELECT * FROM scans WHERE location='TGT'").fetchone()
    assert s["status"] == "done" and s["files_seen"] == len(rels)
    status(cfg, con)


def test_unreachable_skipped(env, capsys):
    cfg, con, ref, tgt = env
    cfg.locations["TGT"].root = str(tgt / "nope")
    run_scan(cfg, con, ["TGT"])
    assert "skipped: TGT unreachable" in capsys.readouterr().out
    assert con.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 0


def test_hash_candidates_only(env):
    cfg, con, ref, tgt = env
    run_scan(cfg, con, None)
    run_hash(cfg, con, None, None)
    a, cp, df = row(con, "REF", "a.jpg"), row(con, "TGT", "copy_of_a.jpg"), row(con, "TGT", "diff.jpg")
    assert a["full_hash"] and a["full_hash"] == cp["full_hash"]
    assert df["partial_hash"] == a["partial_hash"]
    assert df["full_hash"] and df["full_hash"] != a["full_hash"]
    assert a["full_hash"] == full_hash(str(ref / "a.jpg"))
    assert a["partial_hash"] == partial_hash(str(ref / "a.jpg"), 100, 16)
    # reference-only duplicates, zero-byte files and protected/ref pairs are not hashed
    assert row(con, "REF", "only1.bin")["partial_hash"] is None
    assert row(con, "REF", "b.dat")["partial_hash"] is None
    assert row(con, "TGT", "keep\\b.dat")["partial_hash"] is None
    assert row(con, "TGT", "zero1.txt")["partial_hash"] is None
    # deep path file matches its reference twin
    deep = con.execute("SELECT * FROM files WHERE relpath LIKE '%deep.bin'").fetchone()
    assert deep["full_hash"] == row(con, "REF", "deep_ref.bin")["full_hash"] is not None


def test_kinds_filter(env):
    cfg, con, ref, tgt = env
    run_scan(cfg, con, None)
    run_hash(cfg, con, None, ["image"])
    assert row(con, "TGT", "copy_of_a.jpg")["full_hash"]
    assert con.execute("SELECT COUNT(*) FROM files WHERE kind='other' AND partial_hash IS NOT NULL").fetchone()[0] == 0


def test_rescan_modify_and_delete(env):
    cfg, con, ref, tgt = env
    run_scan(cfg, con, None)
    run_hash(cfg, con, None, None)
    assert row(con, "TGT", "copy_of_a.jpg")["full_hash"]
    con.execute("INSERT INTO media(file_id, capture_dt) VALUES (?, '2020-01-01')",
                (row(con, "TGT", "copy_of_a.jpg")["id"],))
    con.commit()
    p = tgt / "copy_of_a.jpg"
    write(p, b"changed content")
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    (tgt / "diff.jpg").unlink()
    run_scan(cfg, con, ["TGT"])
    r = row(con, "TGT", "copy_of_a.jpg")
    assert r["size"] == 15 and r["partial_hash"] is None and r["full_hash"] is None
    assert r["hashed_mtime_ns"] is None
    assert con.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 0
    assert row(con, "TGT", "diff.jpg")["missing"] == 1
    assert row(con, "TGT", "zero1.txt")["missing"] == 0
    assert row(con, "REF", "a.jpg")["missing"] == 0  # other location untouched
    # unchanged file keeps its hash on rescan
    assert row(con, "REF", "a.jpg")["full_hash"]
    run_scan(cfg, con, ["REF"])
    assert row(con, "REF", "a.jpg")["full_hash"]
