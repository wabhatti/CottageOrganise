import io
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cottage import thumbs, tools
from cottage.plan import make_plan
from cottage.web.app import create_app


def _jpeg_bytes(w=200, h=100, orientation=None):
    im = Image.new("RGB", (w, h), (200, 30, 30))
    buf = io.BytesIO()
    if orientation:
        ex = Image.Exif()
        ex[0x0112] = orientation
        im.save(buf, "JPEG", exif=ex)
    else:
        im.save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def client(web_env):
    tmp, roots, cfg, con, add = web_env
    return TestClient(create_app(cfg, testing=True)), cfg, con, add, tmp


def test_thumb_path_layout(tmp_path):
    h = "ab" + "0" * 62
    p = thumbs.thumb_path(h, 256, tmp_path)
    assert p == tmp_path / "256" / "ab" / f"{h}.jpg"
    with pytest.raises(ValueError):
        thumbs.thumb_path(h, 100, tmp_path)
    with pytest.raises(ValueError):
        thumbs.thumb_path("XYZ", 256, tmp_path)


def test_jpeg_exif_rotated_and_cached(client, monkeypatch):
    c, cfg, con, add, tmp = client
    _, h, _ = add("REF", "a.jpg", _jpeg_bytes(200, 100, orientation=6), "image")
    calls = []
    real = thumbs.generate_jpeg
    monkeypatch.setattr(thumbs, "generate_jpeg", lambda s, *a: (calls.append(s), real(s, *a))[1])
    r = c.get(f"/thumb/{h}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert "max-age=86400" in r.headers["cache-control"]
    im = Image.open(io.BytesIO(r.content))
    assert im.height > im.width  # orientation 6 -> rotated to portrait
    r2 = c.get(f"/thumb/{h}")
    assert r2.status_code == 200 and len(calls) == 1
    assert (tmp / "data" / "thumbs" / "256" / h[:2] / f"{h}.jpg").is_file()
    r3 = c.get(f"/thumb/{h}?size=1024")
    assert r3.status_code == 200 and len(calls) == 2


def test_thumb_by_file_id_and_sources(client):
    c, cfg, con, add, tmp = client
    fid, h, _ = add("T1", "p.jpg", _jpeg_bytes(80, 60), "image")
    r = c.get(f"/thumb/file/{fid}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert thumbs.sources_for_hash(cfg, con, h)[0].endswith("p.jpg")


def test_corrupt_image_placeholder_and_marker(client, monkeypatch):
    c, cfg, con, add, tmp = client
    _, h, _ = add("T1", "bad.jpg", b"this is not an image" * 20, "image")
    monkeypatch.setattr(tools, "exiftool_path", lambda: "Z:\\nonexistent\\exiftool.exe")
    r = c.get(f"/thumb/{h}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/svg+xml"
    assert b"<svg" in r.content and b"image" in r.content
    assert (tmp / "data" / "thumbs" / "256" / h[:2] / f"{h}.fail").is_file()
    calls = []
    monkeypatch.setattr(thumbs, "generate_jpeg", lambda s, *a: calls.append(s))
    c.get(f"/thumb/{h}")
    assert calls == []  # remembered failure, not retried


def test_invalid_inputs(client):
    c, cfg, con, add, tmp = client
    assert c.get("/thumb/not-a-hash").status_code == 404
    assert c.get("/thumb/" + "A" * 64).status_code == 404  # uppercase rejected
    assert c.get("/thumb/" + "0" * 64).status_code == 404  # valid but unknown
    assert c.get("/thumb/file/99999").status_code == 404
    _, h, _ = add("T1", "q.jpg", _jpeg_bytes(), "image")
    assert c.get(f"/thumb/{h}?size=999").status_code == 422


def test_no_file_on_disk_gives_placeholder_without_marker(client):
    c, cfg, con, add, tmp = client
    _, h, p = add("T1", "gone.jpg", _jpeg_bytes(), "image")
    p.unlink()
    r = c.get(f"/thumb/{h}")
    assert r.headers["content-type"] == "image/svg+xml"
    assert not list((tmp / "data").rglob("*.fail"))


def _ffmpeg_ok():
    try:
        return bool(tools.ffmpeg_path())
    except tools.ToolMissingError:
        return False


@pytest.mark.skipif(not _ffmpeg_ok(), reason="bundled ffmpeg missing")
def test_video_thumb(client, tmp_path_factory):
    c, cfg, con, add, tmp = client
    out = tmp / "gen.mp4"
    subprocess.run([tools.ffmpeg_path(), "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
                    "-pix_fmt", "yuv420p", str(out)], check=True, creationflags=tools.CREATE_NO_WINDOW)
    _, h, _ = add("T1", "clip.mp4", out.read_bytes(), "video")
    r = c.get(f"/thumb/{h}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    im = Image.open(io.BytesIO(r.content))
    assert max(im.size) <= 256 and im.size[0] > 100


# ---------------------------------------------------------------- hardening (review fixes)
import os
import sys
import time

import blake3

from cottage.config import long_path


def _make_video(path, *inputs_and_filter):
    subprocess.run([tools.ffmpeg_path(), "-v", "error", "-y", *inputs_and_filter, "-pix_fmt", "yuv420p", str(path)],
                   check=True, creationflags=tools.CREATE_NO_WINDOW)


def _mean(jpeg: bytes) -> float:
    from PIL import ImageStat
    return ImageStat.Stat(Image.open(io.BytesIO(jpeg)).convert("L")).mean[0]


def test_video_seek_policy():
    assert thumbs.video_seek(None) == 1.0
    assert thumbs.video_seek(0) == 1.0
    assert thumbs.video_seek(5400) == 60.0      # long movie: capped at 60 s
    assert thumbs.video_seek(300) == 30.0       # 10 %
    assert thumbs.video_seek(4) == 1.0          # min 1 s
    assert thumbs.video_seek(1.0) == 0.0        # too short to seek


@pytest.mark.skipif(not _ffmpeg_ok(), reason="bundled ffmpeg missing")
def test_video_thumb_skips_black_intro(client):
    c, cfg, con, add, tmp = client
    out = tmp / "intro.mp4"
    _make_video(out, "-f", "lavfi", "-i", "color=black:s=160x120:r=10:d=2", "-f", "lavfi",
                "-i", "testsrc=s=160x120:r=10:d=28", "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0")
    fid, h, _ = add("T1", "movie.mp4", out.read_bytes(), "video")
    # the old command (single frame at t=1 s) gives a black frame
    old = subprocess.run([tools.ffmpeg_path(), "-v", "error", "-ss", "1", "-i", str(out), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"], capture_output=True,
                         creationflags=tools.CREATE_NO_WINDOW).stdout
    assert _mean(old) < 20
    con.execute("INSERT INTO media(file_id, duration_s) VALUES (?, 30.0)", (fid,))
    con.commit()
    r = c.get(f"/thumb/{h}")
    assert r.headers["content-type"] == "image/jpeg"
    assert _mean(r.content) > 40  # seeked to ~3 s -> real picture, not the black intro


@pytest.mark.skipif(not _ffmpeg_ok(), reason="bundled ffmpeg missing")
def test_video_wrong_duration_falls_back_to_start(client):
    c, cfg, con, add, tmp = client
    out = tmp / "short.mp4"
    _make_video(out, "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10")
    fid, h, _ = add("T1", "short.mp4", out.read_bytes(), "video")
    con.execute("INSERT INTO media(file_id, duration_s) VALUES (?, 5000.0)", (fid,))  # stale/wrong duration
    con.commit()
    r = c.get(f"/thumb/file/{fid}")
    assert r.headers["content-type"] == "image/jpeg"


def test_ffmpeg_missing_gives_placeholder_without_marker(client, monkeypatch):
    c, cfg, con, add, tmp = client
    _, h, _ = add("T1", "m.mp4", b"\x00" * 500, "video")

    def missing():
        raise tools.ToolMissingError("no ffmpeg")
    monkeypatch.setattr(tools, "ffmpeg_path", missing)
    r = c.get(f"/thumb/{h}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/svg+xml" and b"video" in r.content
    assert not list((tmp / "data").rglob("*.fail"))  # installing ffmpeg later must fix it immediately


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree kill")
def test_run_timeout_kills_whole_tree(tmp_path):
    pidfile = tmp_path / "child.pid"
    code = ("import subprocess,sys,time;"
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
            f"open(r'{pidfile}','w').write(str(p.pid));time.sleep(60)")
    t0 = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        thumbs._run([sys.executable, "-c", code], timeout=2)
    assert time.time() - t0 < 20  # an orphaned child holding stdout must not hang the request
    child = pidfile.read_text()
    out = subprocess.run(["tasklist", "/FI", f"PID eq {child}", "/NH"], capture_output=True, text=True).stdout
    assert child not in out


def test_offline_share_is_skipped_quickly(tmp_path, monkeypatch):
    probes = []

    def slow(path):
        probes.append(path)
        time.sleep(3)
        return True
    monkeypatch.setattr(thumbs, "_raw_exists", slow)
    monkeypatch.setattr(thumbs, "EXISTS_TIMEOUT", 0.3)
    monkeypatch.setattr(thumbs, "_offline", {})
    jpg = tmp_path / "256" / "ab" / "x.jpg"
    srcs = ["\\\\deadhost\\share\\a.jpg", "\\\\deadhost\\share\\b.jpg"]
    t0 = time.time()
    assert thumbs.get_thumb(jpg, srcs, 256) == ("placeholder", "image")
    assert time.time() - t0 < 2
    assert len(probes) == 1  # second path on the same share not probed: share marked offline
    assert not jpg.with_suffix(".fail").exists()


def test_source_order_and_fallback(client):
    c, cfg, con, add, tmp = client
    data = _jpeg_bytes(90, 60)
    _, h, p_t1 = add("T1", "o.jpg", data, "image")
    _, _, p_ref = add("REF", "o.jpg", data, "image")
    _, _, p_t2 = add("T2", "o.jpg", data, "image")
    cfg.locations["REF"].media_reference = True           # NAS: slowest, last
    cfg.locations["T2"].root = "\\\\wr-wk-001\\share"      # network share: middle (never opened here)
    con.execute("INSERT INTO actions(plan_id, file_id, src, dst, full_hash, status, at) VALUES "
                "('p', 1, 'x', 'Q:\\_CO_Quarantine\\o.jpg', ?, 'moved', 0), "
                "('p', 1, 'x', 'Q:\\restored.jpg', ?, 'restored', 0)", (h, h))
    con.commit()
    src = thumbs.sources_for_hash(cfg, con, h)
    assert src[0] == str(p_t1)
    assert set(src[1:3]) == {"\\\\wr-wk-001\\share\\o.jpg", "Q:\\_CO_Quarantine\\o.jpg"}
    assert src[3] == str(p_ref) and len(src) == 4  # restored action not a source
    # first candidate gone -> next existing copy is used
    p_t1.unlink()
    r = thumbs.get_thumb(tmp / "t.jpg", [str(p_t1), str(p_ref)], 256)
    assert r[0] == "file"


def test_long_and_unicode_paths(client):
    c, cfg, con, add, tmp = client
    deep = tmp / "t1" / ("Ünïcødé 日本 & 'q' " + "x" * 60) / ("y" * 80) / ("z" * 80)
    name = "фото ü & ' 写真.jpg"
    full = str(deep / name)
    assert len(full) > 260
    os.makedirs(long_path(str(deep)), exist_ok=True)
    data = _jpeg_bytes(120, 80)
    with open(long_path(full), "wb") as fh:
        fh.write(data)
    rel = full[len(str(tmp / "t1")) + 1:]
    h = blake3.blake3(data).hexdigest()
    con.execute("INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash) "
                "VALUES ('T1', ?, ?, '.jpg', 'image', ?, 1, ?)", (rel, name, len(data), h))
    con.commit()
    r = c.get(f"/thumb/{h}")
    assert r.headers["content-type"] == "image/jpeg"
    assert thumbs._locks == {}  # per-thumb lock entries are released


@pytest.mark.skipif(not _ffmpeg_ok(), reason="bundled ffmpeg missing")
def test_long_unicode_video_path(client):
    c, cfg, con, add, tmp = client
    deep = tmp / "t1" / ("Видео 日本 & " + "v" * 100) / ("w" * 120)
    full = str(deep / "clip ü.mp4")
    assert len(full) > 260
    os.makedirs(long_path(str(deep)), exist_ok=True)
    gen = tmp / "g.mp4"
    _make_video(gen, "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10")
    data = gen.read_bytes()
    with open(long_path(full), "wb") as fh:
        fh.write(data)
    h = blake3.blake3(data).hexdigest()
    con.execute("INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash) "
                "VALUES ('T1', ?, 'clip ü.mp4', '.mp4', 'video', ?, 1, ?)",
                (full[len(str(tmp / "t1")) + 1:], len(data), h))
    con.commit()
    assert c.get(f"/thumb/{h}").headers["content-type"] == "image/jpeg"


def test_video_retry_points():
    assert thumbs.video_retry_points(None) == [10.0, 30.0]
    assert thumbs.video_retry_points(9700) == [2425.0, 4365.0]
    assert thumbs.video_retry_points(4) == []  # too short for later points


@pytest.mark.skipif(not _ffmpeg_ok(), reason="bundled ffmpeg missing")
def test_video_dark_first_frame_tries_later_point(client):
    c, cfg, con, add, tmp = client
    out = tmp / "title.mp4"
    # 15 s black "title card" (first seek point = 6 s is still black), then picture; 25% of 60 s = 15 s
    _make_video(out, "-f", "lavfi", "-i", "color=black:s=160x120:r=10:d=15", "-f", "lavfi",
                "-i", "testsrc=s=160x120:r=10:d=45", "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0")
    fid, h, _ = add("T1", "title.mp4", out.read_bytes(), "video")
    con.execute("INSERT INTO media(file_id, duration_s) VALUES (?, 60.0)", (fid,))
    con.commit()
    r = c.get(f"/thumb/{h}")
    assert r.headers["content-type"] == "image/jpeg" and _mean(r.content) > 40


@pytest.mark.skipif(not _ffmpeg_ok(), reason="bundled ffmpeg missing")
def test_video_all_dark_still_gives_a_frame(client):
    c, cfg, con, add, tmp = client
    out = tmp / "night.mp4"
    _make_video(out, "-f", "lavfi", "-i", "color=black:s=160x120:r=10:d=3")
    _, h, _ = add("T1", "night.mp4", out.read_bytes(), "video")
    r = c.get(f"/thumb/{h}")
    assert r.headers["content-type"] == "image/jpeg"  # dark but real frame, not a failure
