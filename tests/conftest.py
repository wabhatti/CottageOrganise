"""Shared fixture for the viewer tests: temp catalogue + temp folders only (never the real drives/DB)."""
import blake3
import pytest

from cottage import apply as apply_mod
from cottage.config import Config
from cottage.db import connect


@pytest.fixture
def web_env(tmp_path, monkeypatch):
    roots = {n: tmp_path / n for n in ("ref", "t1", "t2")}
    for r in roots.values():
        r.mkdir()
    esc = lambda p: str(p).replace("\\", "\\\\")
    toml = tmp_path / "c.toml"
    toml.write_text(f'''
[settings]
db = "{(tmp_path / 'data' / 'c.db').as_posix()}"
[[location]]
name = "REF"
root = "{esc(roots['ref'])}"
role = "reference"
[[location]]
name = "T1"
root = "{esc(roots['t1'])}"
role = "target"
[[location]]
name = "T2"
root = "{esc(roots['t2'])}"
role = "target"
[kinds]
image = [".jpg"]
video = [".mp4"]
document = [".txt"]
''')
    cfg = Config(toml)
    cfg.db_path = str(tmp_path / "data" / "c.db")
    con = connect(cfg.db_path)
    monkeypatch.setattr(apply_mod, "_volume_root", lambda p: str(tmp_path / "vol"))
    monkeypatch.setattr(apply_mod, "_full_hash", lambda p: blake3.blake3(open(p, "rb").read()).hexdigest())

    def add(loc, rel, data, kind="document"):
        key = {"REF": "ref", "T1": "t1", "T2": "t2"}[loc]
        p = roots[key] / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        st = p.stat()
        h = blake3.blake3(data).hexdigest()
        cur = con.execute(
            "INSERT INTO files(location, relpath, name, ext, kind, size, mtime_ns, full_hash, hashed_mtime_ns) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (loc, rel, p.name, p.suffix, kind, len(data), st.st_mtime_ns, h, st.st_mtime_ns))
        con.commit()
        return cur.lastrowid, h, p

    return tmp_path, roots, cfg, con, add
