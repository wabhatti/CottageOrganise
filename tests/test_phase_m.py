"""Phase M (M1 role model per kind, M2 junk triage + cull plans + triage UI). Temp folders/catalogues only."""
import io
import os
import re
import sqlite3

import blake3
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cottage import apply as apply_mod
from cottage import triage as tri
from cottage.apply import PlanError, apply_plan, purge_quarantine, restore_actions, undo_plan
from cottage.config import Config
from cottage.cull import collapse, make_cull_plan, preview
from cottage.db import connect, plan_kind
from cottage.hashing import run_hash
from cottage.plan import make_plan


def _esc(p):
    return str(p).replace("\\", "\\\\")


@pytest.fixture
def menv(tmp_path, monkeypatch):
    roots = {n: tmp_path / n for n in ("ref", "f", "t1", "off")}
    for r in roots.values():
        r.mkdir()
    toml = tmp_path / "c.toml"
    toml.write_text(f'''
[settings]
db = "{(tmp_path / 'data' / 'c.db').as_posix()}"
[media]
kinds = ["image", "video"]
master = {{ location = "F", path = "Organised\\\\Pics" }}
[[location]]
name = "REF"
root = "{_esc(roots['ref'])}"
role = "reference"
[[location]]
name = "F"
root = "{_esc(roots['f'])}"
role = "target"
[[location]]
name = "T1"
root = "{_esc(roots['t1'])}"
role = "target"
protected_paths = ["Keep"]
[[location]]
name = "OFF"
root = "{_esc(roots['off'])}"
role = "reference"
enabled = false
[kinds]
image = [".jpg", ".png", ".gif"]
video = [".mp4"]
document = [".txt"]
''')
    cfg = Config(toml)
    cfg.db_path = str(tmp_path / "data" / "c.db")
    con = connect(cfg.db_path)
    monkeypatch.setattr(apply_mod, "_volume_root", lambda p: str(tmp_path / "vol"))
    monkeypatch.setattr(apply_mod, "_full_hash", lambda p: blake3.blake3(open(p, "rb").read()).hexdigest())
    key = {"REF": "ref", "F": "f", "T1": "t1", "OFF": "off"}

    def add(loc, rel, data, kind="image", hashed=True):
        p = roots[key[loc]] / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        st = p.stat()
        h = blake3.blake3(data).hexdigest() if hashed else None
        cur = con.execute(
            "INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, hashed_mtime_ns) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (loc, rel, p.name, p.suffix.lower(), kind, len(data), st.st_mtime_ns, h,
                                           st.st_mtime_ns if hashed else None))
        con.commit()
        return cur.lastrowid, p

    return tmp_path, roots, cfg, con, add


def _roles(con, pid):
    return {r["file_id"]: r["role"] for r in con.execute("SELECT file_id, role FROM plan_items WHERE plan_id=?", (pid,))}


# ---------------------------------------------------------------------------------------------- M1 roles
def test_role_of_per_kind(menv):
    tmp, roots, cfg, con, add = menv
    assert cfg.role_of("REF", "x\\a.jpg", "image") == "target"        # WR-WK-002 photo: target
    assert cfg.role_of("REF", "x\\a.txt", "document") == "reference"   # ...but a document stays reference
    assert cfg.role_of("REF", "x\\a.jpg") == "reference"               # kind unknown: today's behaviour
    assert cfg.role_of("F", "Organised\\Pics\\2015\\a.jpg", "video") == "media_master"
    assert cfg.role_of("F", "organised\\pics\\a.jpg", "image") == "media_master"  # case-insensitive
    # non-media files in the master stay protected (the master replaced the old protected_paths entry)
    assert cfg.role_of("F", "Organised\\Pics\\a.txt", "document") == "protected"
    assert cfg.role_of("F", "Organised\\PicsOther\\a.jpg", "image") == "target"
    assert cfg.role_of("T1", "Keep\\a.jpg", "image") == "protected"
    assert cfg.role_of("OFF", "a.jpg", "image") == "absent"
    assert cfg.role_of("NOPE", "a.jpg", "image") == "absent"
    assert "OFF" not in cfg.locations and "OFF" in cfg.all_locations
    with pytest.raises(KeyError):
        cfg.select(["OFF"])
    assert [l.name for l in cfg.select(None)] == ["REF", "F", "T1"]


def test_real_config_parses():
    cfg = Config()
    assert "NAS-Multimedia" not in cfg.locations
    assert cfg.media_master == ("001-F", "organised_multimedia\\picsnvids")
    assert cfg.locations["001-F"].protected_paths == []
    assert cfg.role_of("002-D", "Photos\\a.jpg", "image") == "target"
    assert cfg.role_of("002-D", "Docs\\a.docx", "document") == "reference"
    assert cfg.role_of("001-F", "Organised_Multimedia\\PicsnVids\\2010\\a.jpg", "image") == "media_master"


def test_keeper_rules_and_master_never_moved(menv):
    tmp, roots, cfg, con, add = menv
    d = b"photo-A" * 100
    m1, _ = add("F", "Organised\\Pics\\2015\\a.jpg", d)
    m2, _ = add("F", "Organised\\Pics\\dup\\a.jpg", d)                    # duplicate inside the master
    r1, _ = add("REF", "Photos\\a.jpg", d)                                # WR-WK-002 copy: now a target
    t1, _ = add("T1", "Old\\a.jpg", d)
    p1, _ = add("T1", "Keep\\a.jpg", d)                                   # protected path
    o1, _ = add("OFF", "a.jpg", d)                                        # disabled location: absent
    doc = b"document" * 50
    dr, _ = add("REF", "Docs\\a.txt", doc, "document")
    dt, _ = add("T1", "Docs\\a.txt", doc, "document")
    # no master copy: best target is kept
    e = b"photo-B" * 100
    e1, _ = add("REF", "x\\deep\\b.jpg", e)
    e2, _ = add("T1", "b.jpg", e)
    pid = make_plan(cfg, con, None, "m")
    ro = _roles(con, pid)
    assert ro[m1] == "keep" and ro[m2] == "master_dup"
    assert ro[r1] == "dup" and ro[t1] == "dup" and ro[p1] == "protected_dup"
    assert o1 not in ro
    assert ro[dr] == "keep" and ro[dt] == "dup"
    assert ro[e2] == "keep" and ro[e1] == "dup"
    # a forged plan row asking to move a master copy is refused by apply
    con.execute("UPDATE plan_items SET role='dup' WHERE plan_id=? AND file_id=?", (pid, m2))
    con.commit()
    apply_plan(cfg, con, pid)
    acts = {r["file_id"]: (r["status"], r["message"]) for r in con.execute("SELECT * FROM actions")}
    assert acts[m2][0] == "skipped" and "not a target" in acts[m2][1]
    assert acts[r1][0] == "moved" and acts[t1][0] == "moved"
    assert (roots["f"] / "Organised\\Pics\\dup\\a.jpg").exists()
    assert (roots["f"] / "Organised\\Pics\\2015\\a.jpg").exists()
    assert not (roots["ref"] / "Photos\\a.jpg").exists()
    assert (roots["ref"] / "Docs\\a.txt").exists()


def test_disabled_location_rows_ignored(menv):
    tmp, roots, cfg, con, add = menv
    d = b"zzz" * 100
    o1, _ = add("OFF", "a.jpg", d)
    o2, _ = add("OFF", "b.jpg", d)
    t1, _ = add("T1", "a.jpg", d)
    con.execute("INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, hashed_mtime_ns) "
                "VALUES ('GONE','x.jpg','x.jpg','.jpg','image',300,1,?,1)", (blake3.blake3(d).hexdigest(),))
    con.commit()
    pid = make_plan(cfg, con, None, None)
    assert _roles(con, pid) == {}   # only one enabled copy: no group
    run_hash(cfg, con, None, None)  # must not crash on disabled / unknown rows
    from cottage.triage import run_triage
    run_triage(cfg, con, faces=False)
    assert con.execute("SELECT COUNT(*) FROM triage WHERE file_id IN (?,?)", (o1, o2)).fetchone()[0] == 0


def test_hash_candidates_include_reference_media(menv):
    tmp, roots, cfg, con, add = menv
    add("REF", "p\\a.jpg", b"1" * 500, hashed=False)
    add("REF", "p\\b.jpg", b"2" * 500, hashed=False)   # same size, both on WR-WK-002: images are targets now
    add("REF", "d\\a.txt", b"3" * 400, "document", hashed=False)
    add("REF", "d\\b.txt", b"4" * 400, "document", hashed=False)  # reference documents: never hashed
    run_hash(cfg, con, None, None)
    got = {r["name"]: r["partial_hash"] for r in con.execute("SELECT name, partial_hash FROM files")}
    assert got["a.jpg"] and got["b.jpg"]
    assert got["a.txt"] is None and got["b.txt"] is None


def test_adjust_keep_target_over_master(menv):
    from cottage import adjust
    tmp, roots, cfg, con, add = menv
    d = b"q" * 300
    m, _ = add("F", "Organised\\Pics\\a.jpg", d)
    t, _ = add("T1", "a.jpg", d)
    pid = make_plan(cfg, con, None, None)
    adjust.keep_file(cfg, con, pid, t)
    assert _roles(con, pid) == {t: "keep", m: "master_dup"}


# ---------------------------------------------------------------------------------------------- M2 signals
@pytest.mark.parametrize("rel,name,src", [
    ("Phone\\IMG-20150719-WA0017.jpg", "IMG-20150719-WA0017.jpg", "whatsapp"),
    ("Phone\\VID-20200101-WA0001.mp4", "VID-20200101-WA0001.mp4", "whatsapp"),
    ("WhatsApp Images\\x.jpg", "x.jpg", "whatsapp"),
    ("a\\FB_IMG_1528299341818.jpg", "FB_IMG_1528299341818.jpg", "facebook"),
    ("a\\received_1234567890.jpeg", "received_1234567890.jpeg", "facebook"),
    ("Pictures\\Twitter\\x.jpg", "x.jpg", "x"),
    ("a\\EaBcD12xYzQ1k9z.jpg", "EaBcD12xYzQ1k9z.jpg", "x"),
    ("a\\Screenshot_20200101-101010.png", "Screenshot_20200101-101010.png", "screenshot"),
    ("a\\Screen Shot 2019-01-01 at 10.00.00.png", "Screen Shot 2019-01-01 at 10.00.00.png", "screenshot"),
    ("Downloads\\a.mp4", "a.mp4", "downloads"),
    ("MSP\\Multimedia\\Youtube recipes\\Biryani.mp4", "Biryani.mp4", "downloads"),
    ("v\\Some Movie (2010) [1080p] [YTS.MX].mp4", "Some Movie (2010) [1080p] [YTS.MX].mp4", "downloads"),
    ("Instagram\\a.jpg", "a.jpg", "instagram"),
    ("Telegram Images\\photo_2021-01-01_10-10-10.jpg", "photo_2021-01-01_10-10-10.jpg", "telegram"),
    ("DCIM\\IMG_1234.JPG", "IMG_1234.JPG", "other"),
])
def test_source_of(rel, name, src):
    assert tri.source_of(rel, name) == src


def _f(rel, kind="image", loc="T1"):
    return {"location": loc, "relpath": rel, "name": rel.rsplit("\\", 1)[-1], "ext": os.path.splitext(rel)[1].lower(),
            "kind": kind}


def test_scores_rank_junk_above_camera_photos(menv):
    tmp, roots, cfg, con, add = menv
    cam = tri.signals(cfg, _f("DCIM\\IMG_1234.JPG"), {"make": "Apple", "model": "iPhone 8", "width": 4032,
                                                      "height": 3024, "date_source": "EXIF"})
    wa = tri.signals(cfg, _f("Phone\\IMG-20150719-WA0017.jpg"), {"width": 1600, "height": 1200,
                                                                 "date_source": "filename"})
    shot = tri.signals(cfg, _f("a\\Screenshot_2020.png"), {"width": 1080, "height": 2340, "date_source": "file-mtime"})
    s_cam, r_cam, tags_cam = tri.score(cam, faces=2, face_area=0.05)
    s_wa, r_wa, _ = tri.score(wa, faces=0, face_area=0.0)
    s_shot, r_shot, tags_shot = tri.score(shot, faces=0, face_area=0.0)
    assert s_cam < 20 < 60 < s_wa < s_shot
    assert any("Camera make/model: Apple iPhone 8" in r for r in r_cam)
    assert any("2 face(s) found" in r for r in r_cam) and ",faces," in tags_cam
    assert any("WhatsApp" in r for r in r_wa) and any("No faces found" in r for r in r_wa)
    assert any("Screen-sized picture (1080x2340)" in r for r in r_shot) and ",screen," in tags_shot
    # camera picture without metadata vs with: metadata makes it less junky
    nometa = tri.signals(cfg, _f("x\\a.jpg"), {"width": 800, "height": 600, "date_source": "file-mtime"})
    assert tri.score(nometa)[0] > tri.score(cam)[0]
    tiny = tri.signals(cfg, _f("x\\icon.gif"), {"width": 64, "height": 64})
    s_tiny, r_tiny, _ = tri.score(tiny)
    assert any("Very small" in r for r in r_tiny) and any("GIF" in r for r in r_tiny) and s_tiny >= 90
    # downloaded-looking video
    v = tri.signals(cfg, _f("Videos\\How to make chicken biryani at home easy recipe.mp4", "video"),
                    {"width": 1280, "height": 720, "duration_s": 900.0})
    s_v, r_v, tags_v = tri.score(v)
    assert ",downloaded," in tags_v and s_v >= 70 and any("Title-like" in r for r in r_v)
    pv = tri.signals(cfg, _f("DCIM\\VID_20200101_101010.mp4", "video"),
                     {"make": "samsung", "model": "SM-G960F", "width": 1920, "height": 1080, "duration_s": 30.0})
    assert ",downloaded," not in tri.score(pv)[2] and tri.score(pv)[0] < 20
    # in the master: small bonus towards keeping
    inm = tri.signals(cfg, _f("Organised\\Pics\\x.jpg", loc="F"), {"width": 800, "height": 600})
    assert inm["in_master"] and any("master" in r for r in tri.score(inm)[1])
    assert set(tri.RULES) >= {"src_whatsapp", "faces_some", "camera_meta"}


def _jpeg(img: Image.Image) -> bytes:
    b = io.BytesIO()
    img.save(b, "JPEG")
    return b.getvalue()


needs_model = pytest.mark.skipif(not tri.faces_available(), reason="YuNet model / OpenCV not installed")


@needs_model
def test_face_detection_face_free_images():
    plain = Image.new("RGB", (640, 480), (120, 160, 200))
    assert tri.detect_faces(_jpeg(plain)) == (0, 0.0)
    noisy = Image.effect_noise((800, 600), 60).convert("RGB")
    assert tri.detect_faces(_jpeg(noisy))[0] == 0


@needs_model
def test_run_triage_end_to_end(menv, monkeypatch):
    tmp, roots, cfg, con, add = menv
    wa, _ = add("T1", "Phone\\IMG-20150719-WA0017.jpg", _jpeg(Image.new("RGB", (900, 700), (10, 200, 30))))
    cam, _ = add("F", "Organised\\Pics\\2015\\IMG_1234.jpg", _jpeg(Image.new("RGB", (1200, 900), (200, 10, 30))))
    gone, gp = add("T1", "x\\lost.jpg", _jpeg(Image.new("RGB", (300, 300))))
    gp.unlink()  # offline / missing: skipped and logged, not stored
    con.execute("INSERT INTO media(file_id, make, model, width, height, date_source) VALUES (?, 'Canon', 'EOS', 1200, 900, 'EXIF')",
                (cam,))
    con.commit()
    r = tri.run_triage(cfg, con)
    assert r["faces_done"] == 2 and r["offline"] == 1
    rows = {x["file_id"]: x for x in con.execute("SELECT * FROM triage")}
    assert rows[wa]["faces"] == 0 and rows[wa]["source"] == "whatsapp"
    assert rows[cam]["source"] == "camera" and rows[cam]["score"] < rows[wa]["score"]
    assert rows[gone]["faces"] is None and rows[gone]["model_version"] is None  # scored from names only
    assert con.execute("SELECT COUNT(*) FROM errors WHERE stage='triage'").fetchone()[0] == 1
    # thumbnails were cached (1024 for detection, 256 for the grid)
    assert list((tmp / "data" / "thumbs" / "256").rglob("*.jpg"))
    # resumable: nothing to redo
    calls = []
    monkeypatch.setattr(tri, "analyse_faces", lambda *a: calls.append(a) or ("ok", 0, 0.0, ""))
    tri.run_triage(cfg, con)
    assert len(calls) == 1  # only the missing file is retried
    # a changed file is checked again
    p = roots["t1"] / "Phone\\IMG-20150719-WA0017.jpg"
    p.write_bytes(_jpeg(Image.new("RGB", (900, 700), (1, 2, 3))))
    st = p.stat()
    con.execute("UPDATE files SET size=?, mtime_ns=? WHERE id=?", (st.st_size, st.st_mtime_ns, wa))
    con.commit()
    calls.clear()
    tri.run_triage(cfg, con)
    assert [c[2]["id"] for c in calls] == [wa]  # (the mocked run above recorded the missing one)


def test_triage_faces_mocked_and_rescore(menv, monkeypatch):
    tmp, roots, cfg, con, add = menv
    a, _ = add("T1", "x\\FB_IMG_1.jpg", b"img-a")
    b, _ = add("T1", "x\\IMG_0001.jpg", b"img-b")
    monkeypatch.setattr(tri, "faces_available", lambda: True)
    monkeypatch.setattr(tri, "analyse_faces",
                        lambda cfg, troot, f, d: ("ok", 3, 0.1, "") if f["id"] == b else ("nopreview", None, None, "bad"))
    tri.run_triage(cfg, con)
    rows = {x["file_id"]: x for x in con.execute("SELECT * FROM triage")}
    assert rows[b]["faces"] == 3 and "3 face(s) found" in rows[b]["reasons"]
    assert rows[a]["faces"] is None and "faces not checked" not in rows[a]["reasons"]  # rescore rebuilt reasons
    assert rows[a]["source"] == "facebook" and rows[a]["score"] > rows[b]["score"]
    # cancel stops cleanly
    import threading
    ev = threading.Event()
    ev.set()
    assert tri.run_triage(cfg, con, cancel=ev)["cancelled"]


# ---------------------------------------------------------------------------------------------- M2 cull plans
def test_cull_plan_collapse_apply_restore_purge(menv):
    tmp, roots, cfg, con, add = menv
    junk = b"meme" * 300
    s1, p1 = add("T1", "WhatsApp\\meme.jpg", junk)
    c_master, pm = add("F", "Organised\\Pics\\2019\\meme.jpg", junk)   # identical copy in the master
    c_ref, pr = add("REF", "Phone\\meme.jpg", junk)                     # identical copy on WR-WK-002
    c_prot, pp = add("T1", "Keep\\meme.jpg", junk)                      # protected: never added
    other, po = add("T1", "x\\other.jpg", b"other" * 10, hashed=False)  # unhashed: no collapse, still cullable
    docref, _ = add("REF", "Docs\\a.txt", b"doc" * 5, "document")       # reference document: refused
    c = collapse(cfg, con, [s1, other, docref])
    assert set(c["rows"]) == {s1, c_master, c_ref, other} and c["added"] == 2 and c["refused"] == 1
    pv = preview(cfg, con, [s1, other, docref])
    assert pv["files"] == 4 and pv["master_files"] == 1
    con.execute("INSERT INTO triage_selection(file_id, added) VALUES (?, 1), (?, 1)", (s1, other))
    con.commit()
    pid = make_cull_plan(cfg, con, [s1, other, docref], "junk")
    assert plan_kind(con, pid) == "cull"
    assert set(_roles(con, pid).values()) == {"cull"} and len(_roles(con, pid)) == 4
    assert con.execute("SELECT COUNT(*) FROM triage_selection").fetchone()[0] == 0
    # cull plans cannot be adjusted
    from cottage import adjust
    with pytest.raises(PlanError):
        adjust.skip_group(cfg, con, pid, blake3.blake3(junk).hexdigest())
    apply_plan(cfg, con, pid, dry_run=True)
    assert con.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0
    apply_plan(cfg, con, pid)
    acts = {r["file_id"]: r for r in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    assert {k: v["status"] for k, v in acts.items()} == {s1: "moved", c_master: "moved", c_ref: "moved", other: "moved"}
    assert acts[other]["full_hash"] == blake3.blake3(b"other" * 10).hexdigest()  # hash recorded at move time
    assert not pm.exists() and pp.exists() and not po.exists()
    assert con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "applied"
    # restore one, then purge the rest without any kept copy
    restore_actions(cfg, con, pid, action_ids=[acts[c_ref]["id"]])
    assert pr.exists()
    with pytest.raises(PlanError):
        purge_quarantine(cfg, con, pid, confirm=pid)  # waiting period
    # tamper with one quarantined file (mtime changes, content differs): kept
    qdst = acts[other]["dst"]
    with open(qdst, "wb") as fh:
        fh.write(b"OTHER" * 10)
    r = purge_quarantine(cfg, con, pid, confirm=pid, min_age_days=0)
    assert r["purged"] == 2 and r["failed"] == 1
    assert not os.path.exists(acts[s1]["dst"]) and not os.path.exists(acts[c_master]["dst"])
    assert os.path.exists(qdst)
    msg = con.execute("SELECT message FROM actions WHERE id=?", (acts[other]["id"],)).fetchone()[0]
    assert "hash differs" in msg
    assert pp.exists() and pr.exists()


def test_cull_apply_skips_changed_file_and_undo(menv):
    tmp, roots, cfg, con, add = menv
    a, pa = add("T1", "x\\a.jpg", b"aaaa" * 10)
    b, pb = add("F", "Organised\\Pics\\b.jpg", b"bbbb" * 10)
    pid = make_cull_plan(cfg, con, [a, b])
    pa.write_bytes(b"AAAA" * 11)  # changed after selection
    apply_plan(cfg, con, pid)
    acts = {r["file_id"]: r for r in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    assert acts[a]["status"] == "skipped" and "changed since" in acts[a]["message"]
    assert acts[b]["status"] == "moved" and not pb.exists()
    undo_plan(cfg, con, pid)
    assert pb.exists() and con.execute("SELECT status FROM plans WHERE id=?", (pid,)).fetchone()[0] == "undone"


def test_migration_adds_phase_m_tables(tmp_path):
    from test_phase_b_engine import OLD_SCHEMA
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript(OLD_SCHEMA)
    c.execute("INSERT INTO plans VALUES ('p1', 1.5, '{}', 'applied')")
    c.commit()
    c.close()
    con = connect(str(db))
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"plan_kind", "triage", "triage_selection", "triage_keep"} <= names
    assert plan_kind(con, "p1") == "dedup"
    assert [r[1] for r in con.execute("PRAGMA table_info(plans)")] == ["id", "created", "scope_json", "status"]
    con.close()


# ---------------------------------------------------------------------------------------------- M2 web
@pytest.fixture
def tsite(menv, monkeypatch):
    from cottage.web import data
    from cottage.web.app import create_app
    tmp, roots, cfg, con, add = menv
    data.clear_caches()
    cfg.quarantine_days = 0
    ids = {}
    junk = b"junk" * 100
    ids["wa"] = add("T1", "WhatsApp\\IMG-20200101-WA0001.jpg", junk)[0]
    ids["wa_copy"] = add("F", "Organised\\Pics\\2020\\IMG-20200101-WA0001.jpg", junk)[0]
    ids["shot"] = add("REF", "Pictures\\Screenshot_1.png", b"shot" * 100)[0]
    ids["cam"] = add("T1", "DCIM\\IMG_0001.jpg", b"cam" * 100)[0]
    monkeypatch.setattr(tri, "faces_available", lambda: False)
    tri.run_triage(cfg, con)
    app = create_app(cfg, testing=True)
    c = TestClient(app, follow_redirects=False)
    yield tmp, roots, cfg, con, app, c, ids
    app.state.runner.stop()
    app.state.ui.close()


def _tok(c):
    m = re.search(r'data-csrf="([^"]+)"', c.get("/triage?tab=all").text)
    assert m
    return m.group(1)


def test_triage_page_and_selection(tsite):
    from test_web_controls import finish, job_id, snapshot
    tmp, roots, cfg, con, app, c, ids = tsite
    before = snapshot(cfg.db_path)
    for url in ("/triage", "/triage?tab=all", "/triage?tab=screenshots&min=10&faces=no&year=2020&loc=T1&q=x",
                "/triage?tab=kept", "/triage?tab=bogus&page=99", "/triage/confirm", "/plans", "/jobs"):
        r = c.get(url)
        assert r.status_code == 200, (url, r.text[:300])
    assert snapshot(cfg.db_path) == before  # GETs never write
    page = c.get("/triage?tab=all").text
    assert "IMG-20200101-WA0001.jpg" in page and "Screenshot_1.png" in page
    tok = _tok(c)
    # security: no token / wrong token / foreign origin
    assert c.post("/triage/select", data={"op": "clear"}).status_code == 403
    assert c.post("/triage/select", data={"op": "clear", "csrf": "x"}).status_code == 403
    assert c.post("/triage/select", data={"op": "clear", "csrf": tok},
                  headers={"origin": "http://evil.example"}).status_code == 403
    assert c.post("/triage/keep", data={"ids": "1"}).status_code == 403
    assert c.post("/triage/plan", data={}).status_code == 403
    h = {"x-csrf-token": tok}
    r = c.post("/triage/select", data={"op": "add", "ids": f"{ids['wa']},{ids['shot']}"}, headers=h)
    assert r.json()["n"] == 2
    r = c.post("/triage/select", data={"op": "toggle", "ids": str(ids["shot"])}, headers=h)
    assert r.json()["n"] == 1
    # select all matching: refused unless the count the owner confirmed still matches (nothing is added)
    assert c.post("/triage/select", data={"op": "add_filter", "tab": "screenshots"}, headers=h).status_code == 409
    assert c.post("/triage/select", data={"op": "add_filter", "tab": "screenshots", "expect": "5"},
                  headers=h).status_code == 409
    r = c.post("/triage/select", data={"op": "add_filter", "tab": "screenshots", "expect": "1"}, headers=h)
    assert r.json()["n"] == 2
    assert c.post("/triage/select", data={"op": "bogus"}, headers=h).status_code == 400
    assert c.post("/triage/select", data={"op": "add", "ids": "x"}, headers=h).status_code == 400
    # not junk: drops out of the lists, shows in 'kept'
    c.post("/triage/keep", data={"ids": str(ids["cam"])}, headers=h)
    assert "IMG_0001.jpg" not in c.get("/triage?tab=all").text
    assert "IMG_0001.jpg" in c.get("/triage?tab=kept").text
    # confirm page shows the collapse, then create the plan via a job
    conf = c.get("/triage/confirm").text
    assert "identical copies added" in conf and "in the PicsnVids master" in conf
    form_ = dict(re.findall(r'name="(sig|expect_files|expect_bytes)" value="([^"]*)"', conf))
    assert set(form_) == {"sig", "expect_files", "expect_bytes"} and form_["expect_files"] == "3"
    # the plan is made only from the selection the confirm page showed
    assert c.post("/triage/plan", data={"csrf": tok, "name": "junk"}).status_code == 409
    c.post("/triage/select", data={"op": "remove", "ids": str(ids["shot"])}, headers=h)
    assert c.post("/triage/plan", data={"csrf": tok, "name": "junk", **form_}).status_code == 409
    c.post("/triage/select", data={"op": "add", "ids": str(ids["shot"])}, headers=h)
    r = c.post("/triage/plan", data={"csrf": tok, "name": "junk", **form_})
    jid = job_id(r)
    d, text = finish(app, c, jid)
    assert d["status"] == "done", text
    pid = re.search(r"plan (\S+) created", d["summary"]).group(1)
    assert plan_kind(con, pid) == "cull"
    assert set(_roles(con, pid)) == {ids["wa"], ids["wa_copy"], ids["shot"]}
    assert c.get(f"/plans/{pid}").status_code == 200 and "to delete" in c.get(f"/plans/{pid}").text
    assert "delete (cull)" in c.get("/plans").text
    # files in a live cull plan drop out of the triage lists; selection was cleared
    assert "Screenshot_1.png" not in c.get("/triage?tab=all").text
    assert c.post("/triage/select", data={"op": "add", "ids": ""}, headers=h).json()["n"] == 0
    # dry run + apply through the app
    d, _ = finish(app, c, job_id(c.post(f"/plans/{pid}/dry-run", data={"csrf": tok})))
    assert d["status"] == "done"
    d, text = finish(app, c, job_id(c.post(f"/plans/{pid}/apply", data={"csrf": tok})))
    assert d["status"] == "done", text
    assert not (roots["f"] / "Organised\\Pics\\2020\\IMG-20200101-WA0001.jpg").exists()
    assert c.get(f"/quarantine/{pid}").status_code == 200


def test_triage_job_from_jobs_page(tsite):
    from test_web_controls import finish, job_id
    tmp, roots, cfg, con, app, c, ids = tsite
    tok = _tok(c)
    r = c.post("/jobs/start", data={"csrf": tok, "kind": "triage", "kinds": "image", "limit": "5"})
    d, text = finish(app, c, job_id(r))
    assert d["status"] == "done", text and "files scored" in d["summary"]
    assert c.post("/jobs/start", data={"csrf": tok, "kind": "triage", "locations": "OFF"}).status_code == 400
    assert c.post("/jobs/start", data={"csrf": tok, "kind": "triage", "kinds": "document"}).status_code == 400


# ---------------------------------------------------------------------------------------------- review fixes
def test_master_path_non_media_and_prefix_edges(menv):
    tmp, roots, cfg, con, add = menv
    # a file in the master that is not a [media] kind (sidecar, unlisted extension, kind None) stays protected
    for kind in ("document", "other", "sim_result", None):
        assert cfg.role_of("F", "Organised\\Pics\\2015\\a.xmp", kind) == "protected", kind
    assert cfg.role_of("F", "ORGANISED\\PICS", "other") == "protected"
    # prefix look-alikes are not the master
    assert cfg.role_of("F", "Organised\\Pics2\\a.jpg", "image") == "target"
    assert cfg.role_of("F", "Organised\\Pics2\\a.txt", "document") == "target"
    assert cfg.role_of("F", "Organised\\Pic\\a.jpg", "image") == "target"
    long_rel = "Organised\\Pics\\" + "\\".join(["d" * 40] * 8) + "\\a.jpg"
    assert cfg.role_of("F", long_rel, "image") == "media_master"
    # a trailing backslash / forward slashes in the config path are normalised
    t2 = tmp / "c2.toml"
    t2.write_text(cfg.path.read_text().replace('path = "Organised\\\\Pics"', 'path = "Organised/Pics\\\\"'))
    c2 = Config(t2)
    assert c2.media_master == ("F", "organised\\pics")
    assert c2.role_of("F", "Organised\\Pics\\a.jpg", "image") == "media_master"
    assert c2.role_of("F", "Organised\\Pics2\\a.jpg", "image") == "target"


def test_master_non_media_never_dedup_dup(menv):
    """A non-media copy inside the master (e.g. .jfif not in [kinds]) whose twin sits on WR-WK-002 (reference
    for non-media) must not become a 'dup' and be moved out of the master."""
    tmp, roots, cfg, con, add = menv
    d = b"jfif" * 200
    m, pm = add("F", "Organised\\Pics\\2016\\a.jfif", d, "other")
    r, _ = add("REF", "Downloads\\a.jfif", d, "other")
    t, pt = add("T1", "x\\a.jfif", d, "other")
    pid = make_plan(cfg, con, None, None)
    ro = _roles(con, pid)
    assert ro[r] == "keep" and ro[m] == "protected_dup" and ro[t] == "dup"
    con.execute("UPDATE plan_items SET role='dup' WHERE plan_id=? AND file_id=?", (pid, m))  # forged row
    con.commit()
    apply_plan(cfg, con, pid)
    assert pm.exists() and not pt.exists()


def test_cull_refuses_non_media_selection_and_copies(menv):
    tmp, roots, cfg, con, add = menv
    d = b"same" * 100
    img, pi = add("T1", "x\\a.jpg", d)
    other, po = add("T1", "x\\a.jpg.bak", d, "other")      # identical bytes, not a photo/video
    doc, pd_ = add("T1", "d\\a.txt", b"doc" * 30, "document")
    c = collapse(cfg, con, [img, doc])
    assert set(c["rows"]) == {img} and c["refused"] == 1
    pid = make_cull_plan(cfg, con, [img, doc])
    assert set(_roles(con, pid)) == {img}
    # a forged cull item for a non-media file is refused by apply
    con.execute("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)",
                (pid, f"id:{doc}:90:0", doc, "cull", "forged"))
    con.commit()
    apply_plan(cfg, con, pid)
    acts = {r["file_id"]: r for r in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    assert acts[img]["status"] == "moved"
    assert acts[doc]["status"] == "skipped" and pd_.exists() and po.exists()


def test_cull_collapse_ignores_stale_hash(menv):
    tmp, roots, cfg, con, add = menv
    d = b"meme" * 100
    s, _ = add("T1", "WA\\a.jpg", d)
    stale, _ = add("REF", "x\\a.jpg", d)
    nul, _ = add("REF", "y\\a.jpg", d, hashed=False)
    con.execute("UPDATE files SET hashed_mtime_ns=hashed_mtime_ns-1 WHERE id=?", (stale,))
    con.execute("UPDATE files SET full_hash=? WHERE id=?", (blake3.blake3(d).hexdigest(), nul))  # hash, no mtime
    con.commit()
    assert set(collapse(cfg, con, [s])["rows"]) == {s}
    # a selected file whose hash is stale is itself kept in the plan but pulls in no copies
    assert set(collapse(cfg, con, [stale])["rows"]) == {stale}


def test_cull_apply_rechecks_against_plan_content(menv):
    """A file rescanned after the plan (catalogue updated, hash cleared) is not culled: the content must still
    be what the plan recorded (full hash, or id/size/mtime for a file that had no hash)."""
    tmp, roots, cfg, con, add = menv
    a, pa = add("T1", "x\\a.jpg", b"aaaa" * 10)               # hashed: group = full hash
    b, pb = add("T1", "x\\b.jpg", b"bbbb" * 10, hashed=False)  # unhashed: group = id:size:mtime
    pid = make_cull_plan(cfg, con, [a, b])
    for p, fid, data in ((pa, a, b"AAAA" * 10), (pb, b, b"BBBB" * 11)):
        p.write_bytes(data)
        os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 5 * 10**9))
        st = p.stat()
        # what a rescan does: new size/mtime, hash cleared
        con.execute("UPDATE files SET size=?, mtime_ns=?, full_hash=NULL, hashed_mtime_ns=NULL WHERE id=?",
                    (st.st_size, st.st_mtime_ns, fid))
    con.commit()
    apply_plan(cfg, con, pid)
    acts = {r["file_id"]: r for r in con.execute("SELECT * FROM actions WHERE plan_id=?", (pid,))}
    assert acts[a]["status"] == "skipped" and "not the content" in acts[a]["message"]
    assert acts[b]["status"] == "skipped" and "changed since the plan" in acts[b]["message"]
    assert pa.exists() and pb.exists()


def test_cull_plan_refused_when_totals_differ(menv):
    tmp, roots, cfg, con, add = menv
    d = b"junk" * 100
    s, _ = add("T1", "WA\\a.jpg", d)
    add("REF", "x\\a.jpg", d)
    pv = preview(cfg, con, [s])
    assert pv["files"] == 2
    with pytest.raises(PlanError):
        make_cull_plan(cfg, con, [s], expect_files=1, expect_bytes=len(d))
    assert con.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0
    pid = make_cull_plan(cfg, con, [s], expect_files=pv["files"], expect_bytes=pv["bytes"])
    assert len(_roles(con, pid)) == 2


def test_old_plan_with_disabled_location_rows(menv, monkeypatch):
    """A plan made before Phase M (keeper on the now-disabled NAS) still renders, reports, and applies safely."""
    from cottage import adjust
    from cottage.report import folder_stats, write_report
    from cottage.web import data
    tmp, roots, cfg, con, add = menv
    d = b"nas" * 100
    o, _ = add("OFF", "PicsnVids\\a.jpg", d)
    t, pt = add("T1", "x\\a.jpg", d)
    h = blake3.blake3(d).hexdigest()
    con.execute("INSERT INTO plans(id, created, scope_json, status) VALUES ('20200101-000000', 1, '{}', 'draft')")
    con.executemany("INSERT INTO plan_items(plan_id, group_hash, file_id, role, reason) VALUES (?,?,?,?,?)",
                    [("20200101-000000", h, o, "keep", "old"), ("20200101-000000", h, t, "dup", "old")])
    con.commit()
    pid = "20200101-000000"
    folder_stats(cfg, con, pid)
    write_report(cfg, con, pid)
    data.clear_caches()
    pd_ = data.get_plan_data(cfg, con, pid)
    pd_.folders(cfg, con)
    with pytest.raises(PlanError):
        adjust.keep_file(cfg, con, pid, o)
    apply_plan(cfg, con, pid)
    a = con.execute("SELECT status, message FROM actions WHERE file_id=?", (t,)).fetchone()
    assert a["status"] == "skipped" and "disabled" in a["message"] and pt.exists()


def test_ui_state_writer_waits_for_job_writer(menv):
    """The Triage page writer and the job worker share the catalogue: a long job transaction makes the UI
    writer wait (busy timeout), never fail or corrupt the selection."""
    import threading
    import time as _t
    tmp, roots, cfg, con, add = menv
    a, _ = add("T1", "a.jpg", b"a" * 10)
    ui = tri.UiState(cfg.db_path)
    try:
        job = connect(cfg.db_path)
        job.execute("BEGIN IMMEDIATE")
        job.execute("UPDATE files SET size=size WHERE id=?", (a,))
        t = threading.Thread(target=ui.select, args=([a],))
        t.start()
        _t.sleep(0.5)
        assert t.is_alive()  # waiting for the lock, not failed
        job.commit()
        t.join(10)
        assert not t.is_alive()
        assert con.execute("SELECT COUNT(*) FROM triage_selection WHERE file_id=?", (a,)).fetchone()[0] == 1
        job.close()
    finally:
        ui.close()
