"""Command-line entry point: `cottage <command>`. Each command calls one module function (the contract)."""
from __future__ import annotations

import argparse
import sys

from .apply import PlanError
from .config import Config
from .db import connect


def _csv(v: str | None) -> list[str] | None:
    return [x.strip() for x in v.split(",") if x.strip()] if v else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cottage", description="CottageOrganizer: catalogue, dedup and organise files")
    ap.add_argument("--config", help="path to cottage.toml (default: config/cottage.toml)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="walk locations and catalogue files (read-only)")
    p.add_argument("--location", help="comma-separated location names (default: all)")

    p = sub.add_parser("hash", help="staged hashing of duplicate candidates")
    p.add_argument("--location", help="comma-separated location names (default: all)")
    p.add_argument("--kinds", help="comma-separated kinds, e.g. image,video (default: all)")

    p = sub.add_parser("media", help="read photo/video metadata and resolve capture dates")
    p.add_argument("--location", help="comma-separated location names (default: all)")

    p = sub.add_parser("plan", help="build a duplicate plan (no files touched)")
    p.add_argument("--kinds", help="comma-separated kinds (default: all)")
    p.add_argument("--name", help="optional label stored with the plan")

    p = sub.add_parser("report", help="write HTML + CSV report for a plan")
    p.add_argument("plan_id")

    p = sub.add_parser("apply", help="move a plan's target duplicates to quarantine")
    p.add_argument("plan_id")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--limit", type=int)

    p = sub.add_parser("undo", help="restore everything a plan moved")
    p.add_argument("plan_id")

    p = sub.add_parser("adjust", help="adjust a draft plan: skip a group or folder, keep another copy")
    p.add_argument("plan_id")
    asub = p.add_subparsers(dest="op", required=True)
    q = asub.add_parser("skip-group", help="move no copy of this duplicate group")
    q.add_argument("group_hash")
    q = asub.add_parser("skip-folder", help="move no duplicate in this folder or below")
    q.add_argument("location")
    q.add_argument("folder", help="folder relative to the location root (or its full path)")
    q = asub.add_parser("keep", help="make this file the kept copy of its group")
    q.add_argument("file_id", type=int)
    asub.add_parser("list", help="list the plan's adjustments")
    q = asub.add_parser("remove", help="remove an adjustment")
    q.add_argument("override_id", type=int)

    p = sub.add_parser("restore", help="move selected quarantined files back")
    p.add_argument("plan_id")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--ids", help="comma-separated action ids")
    g.add_argument("--folder", help="original folder (full path); restores the files in it and below")

    p = sub.add_parser("purge", help="Empty quarantine: PERMANENTLY delete a plan's quarantined files")
    p.add_argument("plan_id")
    p.add_argument("--location", help="only files from this location, e.g. 001-E")
    p.add_argument("--confirm", required=True, help="must repeat the plan id")

    p = sub.add_parser("triage", help="score photos/videos as likely junk (face detection; files only read)")
    p.add_argument("--location", help="comma-separated location names (default: all enabled)")
    p.add_argument("--kinds", help="image,video (default: both)")
    p.add_argument("--limit", type=int, help="face-check at most N files this run")
    p.add_argument("--no-faces", action="store_true", help="score from names/metadata only")

    p = sub.add_parser("cull", help="build a draft cull plan (delete via quarantine) from file ids or the "
                                    "Triage page selection")
    p.add_argument("--ids", help="comma-separated file ids (default: the Triage page selection)")
    p.add_argument("--name", help="optional label stored with the plan")

    p = sub.add_parser("file-plan", help="build a draft filing plan: photos/videos with no copy in the media master "
                                         "are copied into <master>\\<year>\\ (hashes files as needed; nothing moved)")
    p.add_argument("--location", help="comma-separated location names (default: all enabled)")
    p.add_argument("--name", help="optional label stored with the plan")

    p = sub.add_parser("file-adjust", help="adjust a draft filing plan")
    p.add_argument("plan_id")
    p.add_argument("op", choices=["set-year", "clear-year", "accept-suggested", "exclude", "include",
                                  "exclude-folder", "set-year-folder"])
    p.add_argument("--ids", help="comma-separated file ids (any copy selects its group)")
    p.add_argument("--year", type=int)
    p.add_argument("--location-name", dest="loc")
    p.add_argument("--folder")

    sub.add_parser("status", help="catalogue summary")

    p = sub.add_parser("serve", help="local web app on 127.0.0.1 (runs engine jobs)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")

    a = ap.parse_args(argv)
    cfg = Config(a.config)
    if a.cmd == "serve":  # pages read the catalogue read-only; only the job worker writes
        from .web.app import serve
        serve(cfg, a.port, not a.no_browser)
        return 0
    con = connect(cfg.db_path)
    try:
        if a.cmd == "scan":
            from .scan import run_scan
            run_scan(cfg, con, _csv(a.location))
        elif a.cmd == "hash":
            from .hashing import run_hash
            run_hash(cfg, con, _csv(a.location), _csv(a.kinds))
        elif a.cmd == "media":
            from .media import run_media
            run_media(cfg, con, _csv(a.location))
        elif a.cmd == "plan":
            from .plan import make_plan
            from .report import write_report
            pid = make_plan(cfg, con, _csv(a.kinds), a.name)
            print(f"plan {pid} created")
            print(f"report: {write_report(cfg, con, pid)}")
        elif a.cmd == "report":
            from .report import write_report
            print(write_report(cfg, con, a.plan_id))
        elif a.cmd == "apply":
            from .apply import apply_plan
            apply_plan(cfg, con, a.plan_id, dry_run=a.dry_run, limit=a.limit)
        elif a.cmd == "undo":
            from .apply import undo_plan
            undo_plan(cfg, con, a.plan_id)
        elif a.cmd == "adjust":
            from . import adjust
            if a.op == "skip-group":
                adjust.skip_group(cfg, con, a.plan_id, a.group_hash)
            elif a.op == "skip-folder":
                adjust.skip_folder(cfg, con, a.plan_id, a.location, a.folder)
            elif a.op == "keep":
                adjust.keep_file(cfg, con, a.plan_id, a.file_id)
            elif a.op == "remove":
                adjust.remove_override(cfg, con, a.plan_id, a.override_id)
            else:
                ovs = adjust.list_overrides(con, a.plan_id)
                for o in ovs:
                    print(f"#{o['id']:<5} {adjust.describe(o)}" + (f"  ({o['note']})" if o["note"] else ""))
                if not ovs:
                    print(f"plan {a.plan_id} has no adjustments")
        elif a.cmd == "restore":
            from .apply import restore_actions
            if a.ids:
                restore_actions(cfg, con, a.plan_id, action_ids=[int(x) for x in _csv(a.ids)])
            else:
                restore_actions(cfg, con, a.plan_id, folder_prefix=a.folder)
        elif a.cmd == "purge":
            from .apply import purge_quarantine
            purge_quarantine(cfg, con, a.plan_id, location=a.location, confirm=a.confirm)
        elif a.cmd == "triage":
            from .triage import run_triage
            run_triage(cfg, con, _csv(a.location), _csv(a.kinds), limit=a.limit,
                       faces=False if a.no_faces else None)
        elif a.cmd == "cull":
            from .cull import make_cull_plan
            ids = [int(x) for x in _csv(a.ids)] if a.ids else \
                [r[0] for r in con.execute("SELECT file_id FROM triage_selection")]
            make_cull_plan(cfg, con, ids, a.name)
        elif a.cmd == "file-plan":
            from .filing import make_file_plan
            make_file_plan(cfg, con, _csv(a.location), a.name)
        elif a.cmd == "file-adjust":
            from .filing import adjust_plan
            adjust_plan(cfg, con, a.plan_id, a.op.replace("-", "_"),
                        file_ids=[int(x) for x in _csv(a.ids)] if a.ids else None, year=a.year,
                        location=a.loc, folder=a.folder)
        elif a.cmd == "status":
            from .scan import status
            status(cfg, con)
    except PlanError as e:
        print(str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted - progress so far is saved", file=sys.stderr)
        return 130
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
