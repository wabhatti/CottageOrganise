"""CottageOrganizer local web app. Binds to 127.0.0.1 only.

Pages (GET) only read the catalogue, through read-only connections. Every change (scan, plan, adjust, apply,
restore, Empty quarantine) is a POST that queues a job; the job worker (cottage/jobs.py) is the only writer.
POSTs need the per-server-start CSRF token, an allowed Host and, if sent, a same-origin Origin header.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import secrets
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import thumbs
from ..apply import PlanError, purge_eligibility
from ..config import Config
from ..cull import preview as cull_preview
from ..cull import selection_sig
from ..db import plan_kind
from ..filing import ADJUST_OPS as FILE_OPS
from ..jobs import JobRunner, read_log
from ..triage import TRIAGE_KINDS, UiState
from . import data

HERE = Path(__file__).resolve().parent
PAGE = 40
QPAGE = 100
HOST = "127.0.0.1"
# Host-header allow-list: stops a web page using DNS rebinding to read this viewer from the browser.
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
TEST_HOST = "testserver"  # the host FastAPI's TestClient sends; allowed only for create_app(..., testing=True)
ROLE_OPTIONS = [("", "all"), ("dup", "dup"), ("bundle_skip", "bundle_skip"), ("skipped", "skipped (adjusted)"),
                ("protected_dup", "protected_dup"), ("reference_dup", "reference_dup"), ("master_dup", "master_dup"),
                ("cull", "cull (to delete)"), ("file", "file (to file)"), ("dup_of_filed", "dup_of_filed"),
                ("needs_date", "needs_date"), ("excluded", "excluded")]
START_KINDS = ("scan", "hash", "media", "plan", "triage")
MAX_SELECT = 200_000  # ids per selection request
MAX_BODY = 1 << 20
ADJUST_WAIT = 15.0


def _pages(page: int, total: int, per: int) -> dict:
    n = max(1, -(-total // per))
    page = min(max(1, page), n)
    lo, hi = max(1, page - 3), min(n, page + 3)
    return {"page": page, "n": n, "total": total, "nums": list(range(lo, hi + 1))}


def create_app(cfg: Config, port: int = 8765, runner: JobRunner | None = None, testing: bool = False) -> FastAPI:
    def job_finished(job: dict) -> None:
        data.clear_caches()  # plan_items / actions / files may have changed
        pid = (job.get("args") or {}).get("plan_id")
        threading.Thread(target=warm, args=(cfg, [pid] if pid else None), daemon=True).start()

    if runner is None:
        runner = JobRunner(cfg, on_finish=job_finished)
    elif runner.on_finish is None:
        runner.on_finish = job_finished

    ui = UiState(cfg.db_path)  # triage selection / 'not junk' marks only (UI state, not catalogue data)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        runner.stop()
        ui.close()

    app = FastAPI(title="CottageOrganizer", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS + ([TEST_HOST] if testing else []))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    tpl = Jinja2Templates(directory=str(HERE / "templates"))
    tpl.env.filters.update(size=data.fmt_size, dur=data.fmt_dur)
    csrf = secrets.token_urlsafe(32)
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    tpl.env.globals.update(db_path=cfg.db_path, csrf=csrf)
    troot = thumbs.thumbs_root(cfg)

    app.state.runner = runner
    app.state.csrf = csrf
    app.state.ui = ui

    def db():
        return data.open_ro(cfg.db_path)

    def render(request: Request, name: str, **ctx):
        con = db()
        try:
            ctx.setdefault("active", data.active_jobs(con))
        finally:
            con.close()
        ctx.setdefault("busy", bool(ctx["active"]) or runner.busy())
        return tpl.TemplateResponse(request, name, ctx)

    def plan_row(con, plan_id: str):
        r = con.execute("SELECT id, created, scope_json, status FROM plans WHERE id=?", (plan_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "no such plan")
        return {"id": r["id"], "status": r["status"], "created": data.fmt_dt(r["created"])}

    # ------------------------------------------------------------ POST security
    async def form(request: Request) -> dict[str, list[str]]:
        """Origin + CSRF checks (Host is checked by the middleware); returns the url-encoded form."""
        origin = request.headers.get("origin")
        if origin is not None and origin not in origins:
            raise HTTPException(403, "cross-origin request refused")
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        body = await request.body()
        if len(body) > MAX_BODY:
            raise HTTPException(413, "request too large")
        fields: dict[str, list[str]] = {}
        if ctype == "application/x-www-form-urlencoded":
            fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        elif body:
            raise HTTPException(415, "form posts only")
        token = request.headers.get("x-csrf-token") or (fields.get("csrf") or [""])[0]
        if not hmac.compare_digest(token.encode(), csrf.encode()):
            raise HTTPException(403, "missing or wrong CSRF token (reload the page)")
        return fields

    def one(f: dict, key: str, default: str = "") -> str:
        return (f.get(key) or [default])[0].strip()

    def many(f: dict, key: str) -> list[str]:
        out = []
        for v in f.get(key) or []:
            out += [x.strip() for x in v.split(",") if x.strip()]
        return out

    def submit(kind: str, args: dict) -> int:
        try:
            return runner.submit(kind, args)
        except PlanError as e:
            raise HTTPException(400, str(e)) from None

    def to_job(jid: int):
        return RedirectResponse(f"/jobs/{jid}", status_code=303)

    def refuse_if_busy():
        if runner.busy():
            raise HTTPException(409, "another job is queued or running; wait for it to finish (see /jobs)")

    def check_plan_for_apply(con, plan_id: str) -> dict:
        plan = plan_row(con, plan_id)
        counts = data.plan_action_counts(con, plan_id)
        if plan["status"] not in ("draft", "partial"):
            raise HTTPException(409, f"plan status is {plan['status']}; only draft or partial plans can run")
        if counts.get("restored"):
            raise HTTPException(409, "this plan has restored files; build a new plan instead of re-applying it")
        return plan

    # ------------------------------------------------------------ dashboard
    @app.get("/")
    def dashboard(request: Request):
        con = db()
        try:
            return render(request, "dashboard.html", nav="dash", locations=data.location_stats(cfg, con),
                          plans=data.plans_list(con), quarantine=data.quarantine_summary(con),
                          recent=data.jobs_list(con, 5))
        finally:
            con.close()

    # ------------------------------------------------------------ jobs
    @app.get("/jobs")
    def jobs_page(request: Request):
        con = db()
        try:
            kinds = sorted({k for k in cfg._ext_kind.values()} | {"sim_result", "other"})
            return render(request, "jobs.html", nav="jobs", jobs=data.jobs_list(con, 50),
                          locations=list(cfg.locations.values()), kinds=kinds, triage_kinds=TRIAGE_KINDS)
        finally:
            con.close()

    @app.get("/jobs/{job_id}")
    def job_page(request: Request, job_id: int):
        con = db()
        try:
            job = data.job_get(con, job_id)
        finally:
            con.close()
        if job is None:
            raise HTTPException(404, "no such job")
        return render(request, "job.html", nav="jobs", job=job)

    @app.get("/jobs/{job_id}/log")
    def job_log(job_id: int, since: int = 0):
        con = db()
        try:
            job = data.job_get(con, job_id)
        finally:
            con.close()
        if job is None:
            raise HTTPException(404, "no such job")
        text, off = read_log(cfg, job_id, max(0, since))
        return JSONResponse({"text": text, "offset": off, "status": job["status"], "summary": job["summary"],
                             "active": job["active"]}, headers={"Cache-Control": "no-store"})

    @app.post("/jobs/start")
    async def job_start(request: Request):
        f = await form(request)
        kind = one(f, "kind")
        if kind not in START_KINDS:
            raise HTTPException(400, "kind must be scan, hash, media, plan or triage")
        args: dict = {}
        if kind in ("scan", "hash", "media"):
            args["locations"] = many(f, "locations")
        if kind in ("hash", "plan", "triage"):
            args["kinds"] = many(f, "kinds")
        if kind == "triage":
            args["locations"] = many(f, "locations")
            lim = one(f, "limit")
            if lim:
                try:
                    args["limit"] = max(0, int(lim))
                except ValueError:
                    raise HTTPException(400, "limit must be a number") from None
        if kind == "plan":
            args["name"] = one(f, "name")[:100]
        return to_job(submit(kind, args))

    @app.post("/jobs/{job_id}/cancel")
    async def job_cancel(request: Request, job_id: int):
        await form(request)
        runner.cancel(job_id)
        return to_job(job_id)

    # ------------------------------------------------------------ plan review
    @app.get("/plans")
    def plans_index(request: Request):
        con = db()
        try:
            return render(request, "plans.html", nav="plans", plans=data.plans_list(con))
        finally:
            con.close()

    @app.get("/plans/{plan_id}")
    def plan_page(request: Request, plan_id: str, page: int = 1, loc: str = "", kind: str = "", q: str = "",
                  min_mb: float = 0.0, role: str = "", sort: str = "reclaim"):
        con = db()
        try:
            plan = plan_row(con, plan_id)
            pkind = plan_kind(con, plan_id)
            pd = data.get_plan_data(cfg, con, plan_id)
            if sort not in ("reclaim", "size", "path"):
                sort = "reclaim"
            groups = pd.filtered(loc, kind, q, min_mb, role, sort)
            pg = _pages(max(1, page), len(groups), PAGE)
            chunk = groups[(pg["page"] - 1) * PAGE: pg["page"] * PAGE]
            ids = [i["file_id"] for g in chunk for i in g["members"]]
            media, moved = data.item_extras(con, plan_id, ids)
            cnt = pd.cnt
            mv = "cull" if pkind == "cull" else "dup"
            totals = {"groups": pd.n_groups, "dup_files": cnt.get(mv, [0, 0])[0],
                      "dup_bytes": cnt.get(mv, [0, 0])[1], "master_dup": cnt.get("master_dup", [0, 0])[0],
                      "file_n": cnt.get("file", [0, 0])[0], "file_bytes": cnt.get("file", [0, 0])[1],
                      "dof_n": cnt.get("dup_of_filed", [0, 0])[0], "dof_bytes": cnt.get("dup_of_filed", [0, 0])[1],
                      "needs_n": cnt.get("needs_date", [0, 0])[0], "excl_n": cnt.get("excluded", [0, 0])[0],
                      "ref_dup": cnt.get("reference_dup", [0, 0])[0],
                      "prot_dup": cnt.get("protected_dup", [0, 0])[0],
                      "bundle_n": cnt.get("bundle_skip", [0, 0])[0], "bundle_bytes": cnt.get("bundle_skip", [0, 0])[1],
                      "skipped_n": cnt.get("skipped", [0, 0])[0], "skipped_bytes": cnt.get("skipped", [0, 0])[1]}
            by_loc = [{"name": k, "root": cfg.locations[k].root if k in cfg.locations else "", "files": v[0],
                       "bytes": v[1]} for k, v in sorted(pd.by_loc.items(), key=lambda kv: -kv[1][1])]
            by_kind = [{"name": k, "files": v[0], "bytes": v[1]}
                       for k, v in sorted(pd.by_kind.items(), key=lambda kv: -kv[1][1])]
            if pkind == "file":  # apply files the 'file' items and quarantines their identical copies
                totals["dup_files"] = totals["file_n"] + totals["dof_n"]
                totals["dup_bytes"] = totals["file_bytes"] + totals["dof_bytes"]
            qs = {"loc": loc, "kind": kind, "q": q, "min_mb": min_mb or "", "role": role, "sort": sort}
            acts = data.plan_action_counts(con, plan_id)
            editable = plan["status"] == "draft" and not acts and pkind == "dedup"
            runnable = plan["status"] in ("draft", "partial") and not acts.get("restored")
            base_qs = "&".join(f"{k}={_q(v)}" for k, v in qs.items() if v != "")
            here = f"/plans/{plan_id}" + (f"?{base_qs}&page={pg['page']}" if base_qs else f"?page={pg['page']}")
            return render(request, "plan.html", nav="plans", plan=plan, totals=totals, by_loc=by_loc,
                          by_kind=by_kind, groups=chunk, media=media, moved=moved, pg=pg, f=qs,
                          locations=pd.locations, kinds=pd.kinds, role_options=ROLE_OPTIONS,
                          base_qs=base_qs, editable=editable, runnable=runnable, acts=acts, here=here,
                          overrides=data.plan_overrides(con, plan_id), pkind=pkind)
        finally:
            con.close()

    @app.get("/plans/{plan_id}/folders")
    def plan_folders(request: Request, plan_id: str):
        con = db()
        try:
            plan = plan_row(con, plan_id)
            pd = data.get_plan_data(cfg, con, plan_id)
            top, _sim, overlap = pd.folders(cfg, con)
            editable = (plan["status"] == "draft" and not data.plan_action_counts(con, plan_id)
                        and plan_kind(con, plan_id) == "dedup")
            return render(request, "folders.html", nav="plans", plan=plan, top=top, overlap=overlap,
                          editable=editable, here=f"/plans/{plan_id}/folders")
        finally:
            con.close()

    @app.post("/plans/{plan_id}/adjust")
    async def plan_adjust(request: Request, plan_id: str):
        f = await form(request)
        op = one(f, "op")
        args: dict = {"plan_id": plan_id, "op": op}
        if op == "skip_group":
            args["group_hash"] = one(f, "group_hash")
            if not thumbs.HASH_RE.match(args["group_hash"]):
                raise HTTPException(400, "bad group hash")
        elif op == "skip_folder":
            args["location"], args["folder"] = one(f, "location"), one(f, "folder")
            if args["location"] not in cfg.locations:
                raise HTTPException(400, "unknown location")
        elif op in ("keep_file", "remove"):
            key = "file_id" if op == "keep_file" else "override_id"
            try:
                args[key] = int(one(f, key))
            except ValueError:
                raise HTTPException(400, f"{key} must be a number") from None
        else:
            raise HTTPException(400, "unknown adjustment")
        con = db()
        try:
            plan_row(con, plan_id)
        finally:
            con.close()
        back = one(f, "back")
        if not back.startswith(f"/plans/{plan_id}") or "//" in back or "\\" in back:
            back = f"/plans/{plan_id}"
        jid = submit("adjust", args)
        status = await asyncio.to_thread(runner.wait, jid, ADJUST_WAIT)  # never block the event loop
        if status == "done":
            return RedirectResponse(back, status_code=303)
        if status == "failed":
            con = db()
            try:
                job = data.job_get(con, jid)
            finally:
                con.close()
            raise HTTPException(409, f"adjustment refused: {job['summary'] if job else ''}")
        return to_job(jid)  # still queued behind another job

    @app.post("/plans/{plan_id}/dry-run")
    async def plan_dry_run(request: Request, plan_id: str):
        await form(request)
        con = db()
        try:
            check_plan_for_apply(con, plan_id)
        finally:
            con.close()
        return to_job(submit("dry_run", {"plan_id": plan_id}))

    @app.post("/plans/{plan_id}/apply")
    async def plan_apply(request: Request, plan_id: str):
        await form(request)
        refuse_if_busy()
        con = db()
        try:
            check_plan_for_apply(con, plan_id)
        finally:
            con.close()
        return to_job(submit("apply", {"plan_id": plan_id}))

    # ------------------------------------------------------------ quarantine
    @app.get("/quarantine")
    def quarantine_index(request: Request):
        con = db()
        try:
            return render(request, "quarantine_index.html", nav="quar", rows=data.quarantine_summary(con))
        finally:
            con.close()

    @app.get("/quarantine/{plan_id}")
    def quarantine_plan(request: Request, plan_id: str, d: str = "", page: int = 1):
        # `d` is only compared against paths stored in the catalogue; it is never opened on disk.
        con = db()
        try:
            plan = plan_row(con, plan_id)
            summary = data.quarantine_summary(con, plan_id)
            lst = data.quarantine_listing(con, plan_id, d)
            files = lst["files"]
            pg = _pages(max(1, page), len(files), QPAGE)
            chunk = files[(pg["page"] - 1) * QPAGE: pg["page"] * QPAGE]
            keepers = data.keeper_paths(cfg, con, plan_id, [f["file_id"] for f in chunk])
            for f in chunk:
                f["keeper"] = keepers.get(f["file_id"], "")
            purge_rows = data.quarantine_locations(cfg, con, plan_id) if plan["status"] in ("applied", "partial") else []
            return render(request, "quarantine_plan.html", nav="quar", plan=plan, summary=summary, d=d,
                          crumbs=data.breadcrumbs(d), folders=lst["folders"], files=chunk, pg=pg,
                          base_qs=f"d={_q(d)}" if d else "", purge_rows=purge_rows, days=cfg.quarantine_days)
        finally:
            con.close()

    @app.post("/quarantine/{plan_id}/restore")
    async def quarantine_restore(request: Request, plan_id: str):
        f = await form(request)
        refuse_if_busy()
        try:
            ids = [int(x) for x in many(f, "ids")]
        except ValueError:
            raise HTTPException(400, "ids must be numbers") from None
        folders = [v.strip() for v in f.get("folders") or [] if v.strip()]
        if not ids and not folders:
            raise HTTPException(400, "nothing selected")
        con = db()
        try:
            plan_row(con, plan_id)
        finally:
            con.close()
        return to_job(submit("restore", {"plan_id": plan_id, "action_ids": ids, "folders": folders}))

    @app.post("/quarantine/{plan_id}/undo")
    async def quarantine_undo(request: Request, plan_id: str):
        await form(request)
        refuse_if_busy()
        con = db()
        try:
            plan_row(con, plan_id)
        finally:
            con.close()
        return to_job(submit("undo", {"plan_id": plan_id}))

    @app.post("/quarantine/{plan_id}/purge")
    async def quarantine_purge(request: Request, plan_id: str):
        f = await form(request)
        refuse_if_busy()
        location = one(f, "location") or None
        confirm = one(f, "confirm")
        if location is not None and location not in cfg.locations:
            raise HTTPException(400, "unknown location")
        if not hmac.compare_digest(confirm.encode(), plan_id.encode()):
            raise HTTPException(400, "type the plan id exactly to confirm")
        con = db()
        try:
            plan = plan_row(con, plan_id)
            if plan["status"] not in ("applied", "partial"):
                raise HTTPException(409, f"plan status is {plan['status']}")
            el = purge_eligibility(cfg, con, plan_id, location)
        finally:
            con.close()
        if not el["files"]:
            raise HTTPException(409, "nothing in quarantine for this selection")
        if not el["ready"]:
            raise HTTPException(409, f"Empty quarantine is available on {data.fmt_dt(el['ready_at'])}")
        return to_job(submit("purge", {"plan_id": plan_id, "location": location, "confirm": confirm}))

    # ------------------------------------------------------------ junk triage
    def tri_filters(src) -> dict:
        get = (lambda k: one(src, k)) if isinstance(src, dict) else (lambda k: (src.get(k) or "").strip())
        tab = get("tab") or "whatsapp"
        if tab not in dict(data.TRIAGE_TABS):
            tab = "whatsapp"
        flt = {"tab": tab, "loc": get("loc"), "q": get("q")[:200], "faces": get("faces"), "year": get("year"),
               "min": get("min")}
        if flt["loc"] and flt["loc"] not in cfg.locations:
            flt["loc"] = ""
        if flt["faces"] not in ("", "yes", "no"):
            flt["faces"] = ""
        if not (flt["year"].isdigit() and len(flt["year"]) == 4):
            flt["year"] = ""
        try:
            flt["min"] = str(max(0, min(100, int(flt["min"])))) if flt["min"] else ""
        except ValueError:
            flt["min"] = ""
        return flt

    @app.get("/triage")
    def triage_page(request: Request, page: int = 1):
        con = db()
        try:
            if not data.triage_ready(con):
                raise HTTPException(503, "catalogue has no triage tables yet; restart the app")
            flt = tri_filters(request.query_params)
            rows, n, b = data.triage_list(cfg, con, flt, page)
            pg = _pages(max(1, page), n, data.TRIAGE_PAGE)
            if pg["page"] != max(1, page) and n:
                rows, n, b = data.triage_list(cfg, con, flt, pg["page"])
            base_qs = "&".join(f"{k}={_q(v)}" for k, v in flt.items() if v)
            return render(request, "triage.html", nav="triage", rows=rows, n=n, b=b, pg=pg, f=flt,
                          tabs=data.TRIAGE_TABS, counts=data.triage_tab_counts(cfg, con),
                          sel=data.selection_totals(con), locations=list(cfg.locations), base_qs=base_qs,
                          years=data.triage_years(con))
        finally:
            con.close()

    def ids_of(f: dict) -> list[int]:
        try:
            ids = [int(x) for x in many(f, "ids")]
        except ValueError:
            raise HTTPException(400, "ids must be numbers") from None
        if len(ids) > MAX_SELECT:
            raise HTTPException(413, "too many ids")
        return ids

    def sel_json() -> JSONResponse:
        con = db()
        try:
            return JSONResponse(data.selection_totals(con), headers={"Cache-Control": "no-store"})
        finally:
            con.close()

    @app.post("/triage/select")
    async def triage_select(request: Request):
        f = await form(request)
        op = one(f, "op")
        if op in ("add", "remove", "toggle"):
            ids = ids_of(f)
            fn = {"add": ui.select, "remove": ui.unselect, "toggle": ui.toggle}[op]
            await asyncio.to_thread(fn, ids)
        elif op in ("add_filter", "remove_filter"):
            con = db()
            try:
                ids = data.triage_ids(cfg, con, tri_filters(f))
            finally:
                con.close()
            # the owner confirmed a count; if the list changed since the page was drawn, select nothing
            exp = one(f, "expect")
            if not exp.isdigit() or int(exp) != len(ids):
                raise HTTPException(409, f"the filter now matches {len(ids):,} files, not the {exp or '?'} shown; "
                                         "reload the page and try again")
            await asyncio.to_thread(ui.select if op == "add_filter" else ui.unselect, ids)
        elif op == "clear":
            await asyncio.to_thread(ui.clear)
        else:
            raise HTTPException(400, "unknown selection op")
        return sel_json()

    @app.post("/triage/keep")
    async def triage_keep(request: Request):
        f = await form(request)
        ids = ids_of(f)
        await asyncio.to_thread(ui.unkeep if one(f, "undo") else ui.keep, ids)
        data.clear_triage_cache()
        return sel_json()

    @app.get("/triage/confirm")
    def triage_confirm(request: Request):
        con = db()
        try:
            ids = data.selection_ids(con)
            pv = cull_preview(cfg, con, ids) if ids else None
            return render(request, "triage_confirm.html", nav="triage", pv=pv, n_sel=len(ids),
                          sig=selection_sig(ids))
        finally:
            con.close()

    @app.post("/triage/plan")
    async def triage_plan(request: Request):
        f = await form(request)
        con = db()
        try:
            ids = data.selection_ids(con)
        finally:
            con.close()
        if not ids:
            raise HTTPException(400, "nothing selected")
        # the plan is made only from the selection the confirm page showed, with the totals it showed
        if not hmac.compare_digest(one(f, "sig").encode(), selection_sig(ids).encode()):
            raise HTTPException(409, "the selection changed after the confirm page was shown; review it again")
        try:
            expect_files, expect_bytes = int(one(f, "expect_files")), int(one(f, "expect_bytes"))
        except ValueError:
            raise HTTPException(400, "expected totals missing; reload the confirm page") from None
        return to_job(submit("cull_plan", {"file_ids": ids, "name": one(f, "name")[:100],
                                           "expect_files": expect_files, "expect_bytes": expect_bytes}))

    # ------------------------------------------------------------ filing (Phase M3)
    def fil_filters(src) -> dict:
        get = (lambda k: one(src, k)) if isinstance(src, dict) else (lambda k: (src.get(k) or "").strip())
        tab = get("tab") or "file"
        if tab not in dict(data.FILING_TABS):
            tab = "file"
        flt = {"tab": tab, "loc": get("loc"), "q": get("q")[:200], "year": get("year")}
        if flt["loc"] and flt["loc"] not in cfg.locations:
            flt["loc"] = ""
        if not (flt["year"].isdigit() and len(flt["year"]) == 4):
            flt["year"] = ""
        return flt

    @app.get("/filing")
    def filing_page(request: Request, plan: str = "", page: int = 1):
        con = db()
        try:
            if not data.filing_ready(con):
                raise HTTPException(503, "catalogue has no filing tables yet; restart the app")
            plans = data.filing_plans(con)
            cur = next((p for p in plans if p["id"] == plan), None) if plan else (plans[0] if plans else None)
            if plan and cur is None:
                raise HTTPException(404, "no such filing plan")
            ctx: dict = {"plans": plans, "cur": cur, "locations": list(cfg.locations.values()),
                         "master": cfg.media_master_root() or "", "tabs": data.FILING_TABS}
            if cur is not None:
                pid = cur["id"]
                flt = fil_filters(request.query_params)
                rows, n = data.filing_list(cfg, con, pid, flt, page)
                pg = _pages(max(1, page), n, data.FILING_PAGE)
                if pg["page"] != max(1, page) and n:
                    rows, n = data.filing_list(cfg, con, pid, flt, pg["page"])
                acts = data.plan_action_counts(con, pid)
                base_qs = "&".join(f"{k}={_q(v)}" for k, v in ({"plan": pid} | flt).items() if v)
                ctx.update(f=flt, rows=rows, pg=pg, base_qs=base_qs, sm=data.filing_summary(con, pid, cur["scope"]),
                           editable=cur["status"] == "draft" and not acts, acts=acts,
                           here=f"/filing?{base_qs}&page={pg['page']}", max_year=time.localtime().tm_year)
            return render(request, "filing.html", nav="filing", **ctx)
        finally:
            con.close()

    @app.post("/filing/build")
    async def filing_build(request: Request):
        f = await form(request)
        return to_job(submit("file_plan", {"locations": many(f, "locations"), "name": one(f, "name")[:100]}))

    @app.post("/filing/{plan_id}/adjust")
    async def filing_adjust(request: Request, plan_id: str):
        f = await form(request)
        op = one(f, "op")
        if op not in FILE_OPS:
            raise HTTPException(400, "unknown filing adjustment")
        con = db()
        try:
            plan_row(con, plan_id)
            if plan_kind(con, plan_id) != "file":
                raise HTTPException(400, "not a filing plan")
        finally:
            con.close()
        args: dict = {"plan_id": plan_id, "op": op}
        if op in ("set_year", "set_year_folder"):
            y = one(f, "year")
            if not y.isdigit():
                raise HTTPException(400, "enter a year")
            args["year"] = int(y)
        if op in ("exclude_folder", "set_year_folder"):
            args["location"], args["folder"] = one(f, "location"), one(f, "folder")
            if args["location"] not in cfg.locations:
                raise HTTPException(400, "unknown location")
        else:
            args["file_ids"] = ids_of(f)
            if not args["file_ids"]:
                raise HTTPException(400, "nothing selected: tick pictures first")
        back = one(f, "back")
        if not back.startswith("/filing?") or "//" in back or "\\" in back:
            back = f"/filing?plan={_q(plan_id)}"
        jid = submit("file_adjust", args)
        status = await asyncio.to_thread(runner.wait, jid, ADJUST_WAIT)
        if status == "done":
            return RedirectResponse(back, status_code=303)
        if status == "failed":
            con = db()
            try:
                job = data.job_get(con, jid)
            finally:
                con.close()
            raise HTTPException(409, f"adjustment refused: {job['summary'] if job else ''}")
        return to_job(jid)

    # ------------------------------------------------------------ thumbnails
    def _send(kind_res):
        what, val = kind_res
        if what == "file":
            return FileResponse(val, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})
        return Response(thumbs.placeholder_svg(val), media_type="image/svg+xml",
                        headers={"Cache-Control": "max-age=300"})

    def _size(size: int) -> int:
        if size not in thumbs.SIZES:
            raise HTTPException(422, "size must be 256 or 1024")
        return size

    @app.get("/thumb/file/{file_id}")
    def thumb_file(file_id: int, size: int = 256):
        size = _size(size)
        con = db()
        try:
            src = thumbs.source_for_file(cfg, con, file_id)
            dur = thumbs.duration_for_file(con, file_id) if src else None
        finally:
            con.close()
        if src is None:
            raise HTTPException(404, "unknown file")
        path, mtime = src
        jpg = thumbs.file_thumb_path(troot, file_id, size, mtime)
        return _send(thumbs.get_thumb(jpg, [path], size, dur))

    @app.get("/thumb/{full_hash}")
    def thumb_hash(full_hash: str, size: int = 256):
        if not thumbs.HASH_RE.match(full_hash):
            raise HTTPException(404, "bad hash")
        size = _size(size)
        jpg = thumbs.thumb_path(full_hash, size, troot)
        if jpg.is_file():
            return _send(("file", jpg))
        con = db()
        try:
            sources = thumbs.sources_for_hash(cfg, con, full_hash)
            dur = thumbs.duration_for_hash(con, full_hash) if sources else None
        finally:
            con.close()
        if not sources:
            raise HTTPException(404, "unknown content")
        return _send(thumbs.get_thumb(jpg, sources, size, dur))

    return app


def _q(v) -> str:
    from urllib.parse import quote
    return quote(str(v), safe="")


def warm(cfg: Config, plan_ids: list[str] | None = None) -> None:
    """Pre-compute the slow read-only aggregates so the first page loads are fast."""
    try:
        con = data.open_ro(cfg.db_path)
        try:
            data.location_stats(cfg, con)
            if data.triage_ready(con):
                data.triage_tab_counts(cfg, con)
            ids = list(plan_ids or []) + [p["id"] for p in data.plans_list(con)[:2]]
            for pid in dict.fromkeys(ids):
                if con.execute("SELECT 1 FROM plans WHERE id=?", (pid,)).fetchone():
                    pd = data.get_plan_data(cfg, con, pid)
                    pd.folders(cfg, con)
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001 - warming is best effort
        print(f"warm-up skipped: {e}")


def serve(cfg: Config, port: int = 8765, open_browser: bool = True) -> None:
    import uvicorn
    app = create_app(cfg, port)
    url = f"http://{HOST}:{port}/"
    print(f"CottageOrganizer at {url}   catalogue: {cfg.db_path}   Ctrl+C to stop")
    threading.Thread(target=warm, args=(cfg,), daemon=True).start()
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=HOST, port=port, log_level="warning")
