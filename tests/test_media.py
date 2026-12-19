import json
import os
import time

import pytest
from PIL import Image

from cottage import db
from cottage.config import Config
from cottage.media import run_media
from cottage.tools import ExifTool, exiftool_path


def _jpeg(path, dto=None, size=(40, 30)):
    im = Image.new("RGB", size, "red")
    if dto:
        ex = Image.Exif()
        ex[0x010F] = "TestMake"
        ex[0x0110] = "TestModel"
        ex.get_ifd(0x8769)[0x9003] = dto
        im.save(path, exif=ex)
    else:
        im.save(path)


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "pics"
    (root / "2017").mkdir(parents=True)
    _jpeg(root / "2017" / "with_exif.jpg", "2015:06:12 14:03:22")
    _jpeg(root / "2017" / "no_exif.jpg")
    _jpeg(root / "2017" / "caf\u00e9 \u5199\u771f.jpg", "2012:01:02 03:04:05")
    toml = tmp_path / "t.toml"
    toml.write_text(
        '[settings]\n[[location]]\nname = "T"\nroot = "%s"\nrole = "target"\n'
        '[[location]]\nname = "GONE"\nroot = "%s"\nrole = "target"\n'
        '[kinds]\nimage = [".jpg"]\n' % (str(root).replace("\\", "\\\\"), str(tmp_path / "nope").replace("\\", "\\\\")))
    cfg = Config(toml)
    con = db.connect(str(tmp_path / "db" / "c.db"))
    for p in sorted((root / "2017").iterdir()):
        st = p.stat()
        con.execute(
            "INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns) VALUES (?,?,?,?,?,?,?)",
            ("T", "2017\\" + p.name, p.name, ".jpg", "image", st.st_size, st.st_mtime_ns))
    con.commit()
    return cfg, con, root


def rows(con):
    return {r["name"]: r for r in con.execute(
        "SELECT f.name, m.* FROM files f JOIN media m ON m.file_id=f.id")}


def test_exiftool_reads_unicode_and_reports_errors(env):
    cfg, con, root = env
    paths = [str(root / "2017" / "caf\u00e9 \u5199\u771f.jpg"), str(root / "missing.jpg")]
    with ExifTool() as et:
        res = et.read(paths, ["DateTimeOriginal"])
        assert res[0]["DateTimeOriginal"] == "2012:01:02 03:04:05"
        assert "Error" in res[1]
        # process still alive after an error
        assert et.read(paths[:1], ["Make"])[0]["Make"] == "TestMake"


def test_run_media(env, capsys):
    cfg, con, root = env
    run_media(cfg, con, None)   # includes unreachable location GONE -> skipped with message
    assert "GONE" in capsys.readouterr().out
    r = rows(con)
    assert len(r) == 3
    a = r["with_exif.jpg"]
    assert (a["capture_dt"], a["date_source"]) == ("2015-06-12 14:03:22", "EXIF")
    assert (a["make"], a["model"], a["width"], a["height"]) == ("TestMake", "TestModel", 40, 30)
    assert json.loads(a["raw_json"])["DateTimeOriginal"] == "2015:06:12 14:03:22"
    b = r["no_exif.jpg"]
    assert (b["capture_dt"][:4], b["date_source"]) == ("2017", "folder")
    u = r["caf\u00e9 \u5199\u771f.jpg"]
    assert (u["capture_dt"], u["date_source"]) == ("2012-01-02 03:04:05", "EXIF")


def test_resume_and_reread_on_mtime_change(env):
    cfg, con, root = env
    run_media(cfg, con, ["T"])
    con.execute("UPDATE media SET make='SENTINEL'")
    con.commit()
    run_media(cfg, con, ["T"])   # nothing pending -> untouched
    assert {r["make"] for r in con.execute("SELECT make FROM media")} == {"SENTINEL"}
    p = root / "2017" / "no_exif.jpg"
    _jpeg(p, "2010:10:10 10:10:10")
    os.utime(p, (time.time() + 5, time.time() + 5))
    con.execute("UPDATE files SET mtime_ns=? WHERE name='no_exif.jpg'", (p.stat().st_mtime_ns,))
    con.commit()
    run_media(cfg, con, ["T"])
    b = rows(con)["no_exif.jpg"]
    assert (b["capture_dt"], b["date_source"]) == ("2010-10-10 10:10:10", "EXIF")
