import io
import sqlite3

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cottage.apply import apply_plan
from cottage.plan import make_plan
from cottage.web import data
from cottage.web.app import create_app


def _jpeg(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def world(web_env):
    tmp, roots, cfg, con, add = web_env
    data.clear_caches()
    for i in range(45):  # > 40 groups -> two pages
        d = _jpeg((i * 5 % 255, 10, 10)) + bytes([i]) * (i + 1)
        add("REF", f"r{i}.jpg", d, "image")
        add("T1", f"Holiday\\sub\\r{i}.jpg" if i % 2 else f"x{i}.jpg", d, "image")
    add("REF", "doc.txt", b"DOC")
    add("T2", "doc2.txt", b"DOC")
    pid = make_plan(cfg, con, None, "web test")
    return tmp, roots, cfg, con, pid, TestClient(create_app(cfg, testing=True))


def test_pages_before_apply(world):
    tmp, roots, cfg, con, pid, c = world
    for url in ("/", "/plans", f"/plans/{pid}", f"/plans/{pid}?page=2", f"/plans/{pid}/folders",
                "/quarantine", f"/quarantine/{pid}", f"/plans/{pid}?page=999"):
        r = c.get(url)
        assert r.status_code == 200, url
    assert "read-only" in c.get("/").text
    assert pid in c.get("/").text
    assert c.get("/plans/nope").status_code == 404
    assert c.get("/quarantine/nope").status_code == 404


def test_pagination_and_filters(world):
    tmp, roots, cfg, con, pid, c = world
    p1 = c.get(f"/plans/{pid}").text
    p2 = c.get(f"/plans/{pid}?page=2").text
    assert p1.count('<section class="group">') == 40
    assert p2.count('<section class="group">') == 6  # 46 groups total
    assert "46 total" in p1
    assert "to quarantine" in p1 and "kept copy" in p1
    t = c.get(f"/plans/{pid}?q=holiday").text
    assert t.count('<section class="group">') == 22
    assert c.get(f"/plans/{pid}?loc=T2").text.count('<section class="group">') == 1
    assert c.get(f"/plans/{pid}?kind=document").text.count('<section class="group">') == 1
    assert c.get(f"/plans/{pid}?role=bundle_skip").text.count('<section class="group">') == 0
    assert c.get(f"/plans/{pid}?min_mb=5").text.count('<section class="group">') == 0
    assert c.get(f"/plans/{pid}?role=dup&sort=path&loc=T1&kind=image&min_mb=0").status_code == 200
    assert c.get(f"/plans/{pid}?sort=bogus").status_code == 200


def test_after_apply_quarantine_lists_moved(world):
    tmp, roots, cfg, con, pid, c = world
    apply_plan(cfg, con, pid)
    assert "quarantined" in c.get(f"/plans/{pid}").text
    assert pid in c.get("/quarantine").text
    root = c.get(f"/quarantine/{pid}").text
    assert "46" in root and "Holiday" not in root  # top level lists the drive root only
    t1 = str(roots["t1"])
    page = c.get(f"/quarantine/{pid}", params={"d": t1}).text
    assert "Holiday" in page and "x0.jpg" in page
    sub = c.get(f"/quarantine/{pid}", params={"d": t1 + "\\Holiday\\sub"}).text
    assert "r1.jpg" in sub and "kept copy" in sub and "_CO_Quarantine" in sub
    assert "/thumb/" in sub
    # thumbnail of a quarantined file still renders (source = quarantine copy or reference copy)
    h = con.execute("SELECT full_hash FROM actions WHERE status='moved' LIMIT 1").fetchone()[0]
    assert c.get(f"/thumb/{h}").headers["content-type"] == "image/jpeg"
    # the viewer never changed the catalogue
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='moved'").fetchone()[0] == 46


def test_connection_is_read_only(world):
    tmp, roots, cfg, con, pid, c = world
    ro = data.open_ro(cfg.db_path)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO scans(location, started) VALUES ('x', 1)")
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM plans")
    ro.close()


def test_no_write_sql_in_web_package():
    import pathlib, re
    root = pathlib.Path(data.__file__).parent
    for p in list(root.glob("*.py")) + list(root.glob("templates/*.html")):
        assert not re.search(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", p.read_text(encoding="utf-8"), re.I), p


def test_split_src_and_breadcrumbs():
    assert data.split_src("D:\\a\\b\\c.jpg") == (["D:", "a", "b"], "c.jpg")
    assert data.split_src("\\\\srv\\share\\x\\y.jpg") == (["\\\\srv\\share", "x"], "y.jpg")
    assert [c["name"] for c in data.breadcrumbs("D:\\a\\b")] == ["D:", "a", "b"]


# ---------------------------------------------------------------- hardening (review fixes)
def test_paths_are_html_escaped(web_env):
    tmp, roots, cfg, con, add = web_env
    data.clear_caches()
    evil = 'a"b<script>alert(1)</script>&\'q.jpg'
    h = "e" * 64
    for loc in ("REF", "T1"):  # catalogue rows only; nothing on disk needs this name
        con.execute("INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, "
                    "hashed_mtime_ns) VALUES (?, ?, ?, '.jpg', 'image', 10, 1, ?, 1)", (loc, evil, evil, h))
    con.commit()
    pid = make_plan(cfg, con, None, "esc")
    t = TestClient(create_app(cfg, testing=True)).get(f"/plans/{pid}").text
    assert "<script>alert(1)</script>" not in t
    assert "&lt;script&gt;" in t and "a&#34;b" in t  # attribute values cannot be broken out of


def test_foreign_host_header_rejected(world):
    tmp, roots, cfg, con, pid, c = world
    assert c.get("/", headers={"host": "evil.example"}).status_code == 400  # DNS-rebinding guard
    assert c.get("/", headers={"host": "127.0.0.1:8765"}).status_code == 200
    assert c.get("/", headers={"host": "localhost:8765"}).status_code == 200


def test_restored_actions_not_counted(world):
    from cottage.apply import undo_plan
    tmp, roots, cfg, con, pid, c = world
    apply_plan(cfg, con, pid)
    undo_plan(cfg, con, pid)
    assert con.execute("SELECT COUNT(*) FROM actions WHERE status='restored'").fetchone()[0] == 46
    page = c.get(f"/plans/{pid}").text
    assert '<span class="badge dup">quarantined</span>' not in page
    assert '<span class="badge dup">to quarantine</span>' in page
    assert data.quarantine_summary(con) == []
    assert "Nothing is in quarantine" in c.get("/quarantine").text
