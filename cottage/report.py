"""HTML + CSV report for a plan."""
from __future__ import annotations

import csv
import json
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from jinja2 import Environment

from .config import Config

TEMPLATE = r"""<!doctype html><html><head><meta charset="utf-8"><title>CottageOrganizer plan {{ plan_id }}</title>
<style>
body{font:14px/1.45 Segoe UI,Arial,sans-serif;margin:24px;color:#222;max-width:1400px}
h1{margin-bottom:4px}h2{margin-top:32px;border-bottom:2px solid #ddd;padding-bottom:4px;cursor:pointer}
table{border-collapse:collapse;margin:8px 0;width:100%}th,td{border:1px solid #ddd;padding:4px 8px;text-align:left;vertical-align:top}
th{background:#f3f5f7}td.n{text-align:right;white-space:nowrap}.cards{display:flex;gap:16px;flex-wrap:wrap}
.card{background:#f3f5f7;border-radius:8px;padding:12px 18px}.card b{display:block;font-size:22px}
.keep{color:#1a7f37}.dup{color:#b42318}.muted{color:#777}code{font-size:12px;word-break:break-all}
details{margin:6px 0;border:1px solid #e3e3e3;border-radius:6px;padding:4px 10px}summary{cursor:pointer}
#flt{padding:6px;width:320px;margin:8px 0}.hide{display:none}
</style></head><body>
<h1>Duplicate plan {{ plan_id }}</h1>
<div class="muted">Status: {{ status }} &middot; created {{ created }} &middot; scope: {{ scope }}</div>
<div class="cards">
<div class="card"><b>{{ totals.groups }}</b>duplicate groups</div>
<div class="card"><b>{{ totals.dup_files }}</b>dup files (to quarantine)</div>
<div class="card"><b>{{ totals.gb }} GB</b>reclaimable on targets</div>
<div class="card"><b>{{ totals.ref_dup }}</b>reference dups (report only)</div>
<div class="card"><b>{{ totals.prot_dup }}</b>protected dups (report only)</div>
<div class="card"><b>{{ totals.bundle_n }}</b>left in app/help folders ({{ totals.bundle_gb }} GB)</div>
{% if totals.skipped_n %}<div class="card"><b>{{ totals.skipped_n }}</b>skipped by adjustments ({{ totals.skipped_gb }} GB)</div>{% endif %}
</div>
{% if overrides %}<h2>Adjustments ({{ overrides|length }})</h2>
<table><tr><th>#</th><th>Adjustment</th><th>Note</th></tr>
{% for o in overrides %}<tr><td class="n">{{ o.id }}</td><td><code>{{ o.text }}</code></td><td>{{ o.note or '' }}</td></tr>{% endfor %}</table>{% endif %}
<p class="muted">Nothing is deleted: duplicates move to _CO_Quarantine on the same drive and can be undone.</p>
<input id="flt" placeholder="filter tables / groups by text..." oninput="f(this.value)">
<h2>Reclaimable by target location</h2>
<table><tr><th>Location</th><th>Root</th><th>Files</th><th>GB</th></tr>
{% for r in by_loc %}<tr><td>{{ r.name }}</td><td><code>{{ r.root }}</code></td><td class="n">{{ r.files }}</td><td class="n">{{ r.gb }}</td></tr>{% endfor %}</table>
<h2>Reclaimable by kind</h2>
<table><tr><th>Kind</th><th>Files</th><th>GB</th></tr>
{% for r in by_kind %}<tr><td>{{ r.name }}</td><td class="n">{{ r.files }}</td><td class="n">{{ r.gb }}</td></tr>{% endfor %}</table>
<h2>Top {{ top_folders|length }} target folders by reclaimable bytes</h2>
<table class="flt"><tr><th>Folder</th><th>Dup files</th><th>MB</th></tr>
{% for r in top_folders %}<tr><td><code>{{ r.path }}</code></td><td class="n">{{ r.files }}</td><td class="n">{{ r.mb }}</td></tr>{% endfor %}</table>
<h2>Left in place: copies inside app / help / web-page folders ({{ bundle|length }} folders)</h2>
<p class="muted">These folders also hold program or web files, so moving a picture would break them. Not quarantined.</p>
<table class="flt"><tr><th>Folder</th><th>Files left</th><th>MB</th></tr>
{% for r in bundle %}<tr><td><code>{{ r.path }}</code></td><td class="n">{{ r.files }}</td><td class="n">{{ r.mb }}</td></tr>{% endfor %}</table>
<h2>Folder overlap: target folders &ge; 90% duplicate ({{ overlap|length }})</h2>
<p class="muted">Likely whole-folder copies. Folders with &ge; 20 files or &ge; 100 MB; subfolders with the same % as a listed parent are omitted.</p>
<table class="flt"><tr><th>Folder</th><th>Files</th><th>Dup files</th><th>Total MB</th><th>Dup MB</th><th>% bytes dup</th></tr>
{% for r in overlap %}<tr><td><code>{{ r.path }}</code></td><td class="n">{{ r.files }}</td><td class="n">{{ r.dupfiles }}</td><td class="n">{{ r.mb }}</td><td class="n">{{ r.dupmb }}</td><td class="n">{{ r.pct }}</td></tr>{% endfor %}</table>
<h2>Simulation result files per target folder (informational potential savings, top {{ sim|length }})</h2>
<table class="flt"><tr><th>Folder</th><th>Files</th><th>GB</th></tr>
{% for r in sim %}<tr><td><code>{{ r.path }}</code></td><td class="n">{{ r.files }}</td><td class="n">{{ r.gb }}</td></tr>{% endfor %}</table>
<h2>Duplicate groups (first {{ groups|length }} by reclaimable bytes)</h2>
<div id="groups">
{% for g in groups %}<details class="g"><summary>{{ g.mb }} MB reclaimable &middot; {{ g.n }} files &middot; {{ g.kind }} &middot; <code>{{ g.keeper_name }}</code></summary>
<table><tr><th>Role</th><th>Path</th><th>Size</th><th>Reason</th></tr>
{% for i in g.rows %}<tr><td class="{{ 'keep' if i.role=='keep' else ('dup' if i.role=='dup' else 'muted') }}">{{ i.role }}</td><td><code>{{ i.path }}</code></td><td class="n">{{ i.size }}</td><td>{{ i.reason }}</td></tr>{% endfor %}</table></details>
{% endfor %}</div>
<script>
function f(v){v=v.toLowerCase();document.querySelectorAll('table.flt tr').forEach(function(r,i){if(r.querySelector('th'))return;r.classList.toggle('hide',v&&r.textContent.toLowerCase().indexOf(v)<0)});
document.querySelectorAll('details.g').forEach(function(d){d.classList.toggle('hide',v&&d.textContent.toLowerCase().indexOf(v)<0)})}
document.querySelectorAll('h2').forEach(function(h){h.onclick=function(){var n=h.nextElementSibling;while(n&&n.tagName!='H2'){n.style.display=n.style.display=='none'?'':'none';n=n.nextElementSibling}}});
</script></body></html>"""


def _dirname(rel: str) -> str:
    i = rel.rfind("\\")
    return rel[:i] if i >= 0 else ""


def _parent(d: str) -> str | None:
    if not d:
        return None
    return _dirname(d)


def _ts(ns: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ns / 1e9))
    except (OSError, ValueError, OverflowError):
        return ""


def _loc(cfg: Config, loc: str):
    """Location for display: disabled locations too (rows of old plans); unknown ones get a stand-in."""
    from .config import Location
    return getattr(cfg, "all_locations", {}).get(loc) or cfg.locations.get(loc) or Location(loc, f"<{loc}>", "reference")


def _fdir(cfg: Config, loc: str, d: str) -> str:
    return _loc(cfg, loc).full_path(d) if d else _loc(cfg, loc).root


def folder_stats(cfg: Config, con: sqlite3.Connection, plan_id: str) -> tuple[list[dict], list[dict], list[dict]]:
    """Folder aggregates for a plan: (top_folders, sim, overlap). Pure read; shared with the web viewer."""
    # ---- folder aggregates: immediate-dir dict streamed from SQL, rolled up to ancestors ----
    # value: [files, bytes, dupfiles, dupbytes, simfiles, simbytes]
    imm: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0, 0])
    targets = [n for n, l in cfg.locations.items() if l.role == "target"]
    if targets:
        q = ("SELECT f.location, f.relpath, f.size, f.kind, (p.file_id IS NOT NULL) AS isdup FROM files f "
             "LEFT JOIN plan_items p ON p.file_id=f.id AND p.plan_id=? AND p.role='dup' "
             "WHERE f.missing=0 AND f.location IN (%s)" % ",".join("?" * len(targets)))
        for r in con.execute(q, [plan_id] + targets):
            a = imm[(r["location"], _dirname(r["relpath"]))]
            a[0] += 1
            a[1] += r["size"]
            if r["isdup"]:
                a[2] += 1
                a[3] += r["size"]
            if r["kind"] == "sim_result":
                a[4] += 1
                a[5] += r["size"]
    top = sorted(((v[3], v[2], k) for k, v in imm.items() if v[2]), reverse=True)[:50]
    top_folders = [{"path": _fdir(cfg, k[0], k[1]), "files": n, "mb": f"{b / 1e6:.1f}", "location": k[0],
                    "folder": k[1]} for b, n, k in top]
    simtop = sorted(((v[5], v[4], k) for k, v in imm.items() if v[4]), reverse=True)[:30]
    sim = [{"path": _fdir(cfg, k[0], k[1]), "files": n, "gb": f"{b / 1e9:.2f}"} for b, n, k in simtop]

    roll: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for (loc, d), v in imm.items():
        cur_d: str | None = d
        while True:
            a = roll[(loc, cur_d)]
            for i in range(4):
                a[i] += v[i]
            cur_d = _parent(cur_d)
            if cur_d is None:
                break
    listed: dict[tuple[str, str], float] = {}
    overlap = []
    for (loc, d), v in sorted(roll.items(), key=lambda kv: (kv[0][1].count("\\"), kv[0])):
        if not d or v[3] == 0 or not (v[0] >= 20 or v[1] >= 100_000_000) or v[1] == 0:
            continue
        pct = round(100.0 * v[3] / v[1], 1)
        if pct < 90:
            continue
        anc, skip = _parent(d), False
        while anc:
            if listed.get((loc, anc)) == pct:
                skip = True
                break
            anc = _parent(anc)
        listed[(loc, d)] = pct
        if not skip:
            overlap.append({"path": _fdir(cfg, loc, d), "location": loc, "folder": d, "files": v[0], "dupfiles": v[2], "mb": f"{v[1] / 1e6:.1f}",
                            "dupmb": f"{v[3] / 1e6:.1f}", "pct": f"{pct:.1f}", "_b": v[3]})
    overlap.sort(key=lambda r: -r["_b"])
    return top_folders, sim, overlap


def write_report(cfg: Config, con: sqlite3.Connection, plan_id: str) -> str:
    plan = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise SystemExit(f"no such plan {plan_id}")
    out = Path(cfg.db_path).parent / "plans" / plan_id
    out.mkdir(parents=True, exist_ok=True)

    def full(loc: str, rel: str) -> str:
        return _loc(cfg, loc).full_path(rel)

    def fdir(loc: str, d: str) -> str:
        return _fdir(cfg, loc, d)

    # ---- CSV (streamed) ----
    with open(out / "duplicates.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["group_hash", "role", "location", "relpath", "size", "mtime", "kind", "reason",
                    "keeper_location", "keeper_relpath"])
        cur = con.execute(
            "SELECT p.group_hash, p.role, p.reason, f.location, f.relpath, f.size, f.mtime_ns, f.kind, "
            "k.location AS kl, k.relpath AS kr FROM plan_items p JOIN files f ON f.id=p.file_id "
            "LEFT JOIN plan_items pk ON pk.plan_id=p.plan_id AND pk.group_hash=p.group_hash AND pk.role='keep' "
            "LEFT JOIN files k ON k.id=pk.file_id WHERE p.plan_id=? ORDER BY p.group_hash, p.role", (plan_id,))
        for r in cur:
            w.writerow([r["group_hash"], r["role"], r["location"], r["relpath"], r["size"], _ts(r["mtime_ns"]),
                        r["kind"], r["reason"], r["kl"] or "", r["kr"] or ""])

    # ---- headline aggregates (SQL) ----
    cnt = {r["role"]: (r["n"], r["b"]) for r in con.execute(
        "SELECT p.role, COUNT(*) n, COALESCE(SUM(f.size),0) b FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? GROUP BY p.role", (plan_id,))}
    groups_n = con.execute("SELECT COUNT(DISTINCT group_hash) FROM plan_items WHERE plan_id=?", (plan_id,)).fetchone()[0]
    dupn, dupb = cnt.get("dup", (0, 0))
    totals = {"groups": groups_n, "dup_files": dupn, "gb": f"{dupb / 1e9:.2f}",
              "ref_dup": cnt.get("reference_dup", (0, 0))[0], "prot_dup": cnt.get("protected_dup", (0, 0))[0],
              "bundle_n": cnt.get("bundle_skip", (0, 0))[0], "bundle_gb": f"{cnt.get('bundle_skip', (0, 0))[1] / 1e9:.2f}",
              "skipped_n": cnt.get("skipped", (0, 0))[0], "skipped_gb": f"{cnt.get('skipped', (0, 0))[1] / 1e9:.2f}"}
    overrides = []
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_overrides'").fetchone():
        from .adjust import describe
        overrides = [{"id": o["id"], "text": describe(dict(o)), "note": o["note"]} for o in con.execute(
            "SELECT * FROM plan_overrides WHERE plan_id=? ORDER BY id", (plan_id,))]
    bundle = [{"path": fdir(r["location"], _dirname(r["relpath"])), "files": r["n"], "mb": f"{r['b'] / 1e6:.1f}"}
              for r in con.execute(
        "SELECT f.location, f.relpath, COUNT(*) n, SUM(f.size) b FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? AND p.role='bundle_skip' GROUP BY f.location, "
        "CASE WHEN instr(f.relpath, '\\')>0 THEN rtrim(f.relpath, replace(f.relpath, '\\', '')) ELSE '' END "
        "ORDER BY b DESC LIMIT 200", (plan_id,))]
    by_loc = [{"name": r["location"], "root": _loc(cfg, r["location"]).root, "files": r["n"],
               "gb": f"{r['b'] / 1e9:.2f}"} for r in con.execute(
        "SELECT f.location, COUNT(*) n, SUM(f.size) b FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? AND p.role='dup' GROUP BY f.location ORDER BY b DESC", (plan_id,))]
    by_kind = [{"name": r["kind"], "files": r["n"], "gb": f"{r['b'] / 1e9:.2f}"} for r in con.execute(
        "SELECT f.kind, COUNT(*) n, SUM(f.size) b FROM plan_items p JOIN files f ON f.id=p.file_id "
        "WHERE p.plan_id=? AND p.role='dup' GROUP BY f.kind ORDER BY b DESC", (plan_id,))]

    top_folders, sim, overlap = folder_stats(cfg, con, plan_id)

    # ---- first 500 groups ----
    groups = []
    for g in con.execute(
            "SELECT p.group_hash, SUM(CASE WHEN p.role='dup' THEN f.size ELSE 0 END) rec FROM plan_items p "
            "JOIN files f ON f.id=p.file_id WHERE p.plan_id=? GROUP BY p.group_hash ORDER BY rec DESC, p.group_hash LIMIT 500",
            (plan_id,)).fetchall():
        items = []
        keeper_name = ""
        kind = ""
        for i in con.execute(
                "SELECT p.role, p.reason, f.location, f.relpath, f.size, f.kind, f.name FROM plan_items p "
                "JOIN files f ON f.id=p.file_id WHERE p.plan_id=? AND p.group_hash=? "
                "ORDER BY (p.role='keep') DESC, f.location, f.relpath", (plan_id, g["group_hash"])):
            if i["role"] == "keep":
                keeper_name = i["name"]
            kind = i["kind"]
            items.append({"role": i["role"], "path": full(i["location"], i["relpath"]),
                          "size": f"{i['size']:,}", "reason": i["reason"]})
        groups.append({"mb": f"{g['rec'] / 1e6:.1f}", "n": len(items), "kind": kind,
                       "keeper_name": keeper_name, "rows": items})

    env = Environment(autoescape=True)
    try:
        scope = json.dumps({k: v for k, v in json.loads(plan["scope_json"] or "{}").items()
                            if k in ("kinds", "name")})
    except ValueError:
        scope = ""
    html = env.from_string(TEMPLATE).render(
        plan_id=plan_id, status=plan["status"], created=_ts(int(plan["created"] * 1e9)), scope=scope,
        totals=totals, by_loc=by_loc, by_kind=by_kind, top_folders=top_folders, overlap=overlap,
        sim=sim, groups=groups, bundle=bundle, overrides=overrides)
    path = out / "report.html"
    path.write_text(html, encoding="utf-8")
    return str(path)
