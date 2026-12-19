# Phase B — controls: build spec

Context: `docs/SPEC.md` (engine), `docs/APP_PLAN.md`, `docs/PHASE_A_SPEC.md` (viewer, built). Phase B lets
the app **run** the engine and **change** plans. It is the first phase where the app moves or deletes files,
so safety rules come first.

## Golden rules (unchanged, now enforced in the app too)
1. Reference locations (WR-WK-002, NAS) and protected paths are never moved, restored over, or deleted.
2. Only `_CO_Quarantine` contents can ever be deleted, only by **Empty quarantine**, only for files a plan
   moved there, only after the waiting period, only after re-checking the kept copy still exists.
3. Every move is hash-verified immediately before it happens and logged (`actions` + manifest CSV).
4. One job at a time. Pages stay read-only connections; only the job worker opens a writable connection.

## 1. Engine changes (each also gets a CLI command; the app calls the same functions)

### 1a. Plan adjustments (draft plans only)
New table `plan_overrides(id, plan_id, op, group_hash, location, folder, file_id, note, created)`,
`op` ∈ `skip_group`, `skip_folder`, `keep_file`, plus `undo_override` by deleting the row.
- `skip_group(plan, group_hash)` — no member of the group is moved.
- `skip_folder(plan, location, folder)` — no `dup` whose relpath is in that folder **or below** is moved.
- `keep_file(plan, file_id)` — make that member the keeper. Allowed only if it is in the group and is not
  already keeper. If the old keeper is a target copy it becomes `dup`; a reference/protected old keeper
  stays as `reference_dup`/`protected_dup`. A target copy may be chosen as keeper even if a reference copy
  exists (then the reference copy becomes `reference_dup`, the other target copies stay `dup`).
- After any change, recompute the plan's effective roles into `plan_items` (`skipped` is a new role,
  reason names the override) and update `plans.scope_json` totals. Plans with any `actions` cannot be
  adjusted (refuse). The report (`cottage report`) reflects overrides.
- CLI: `cottage adjust <plan> skip-group <hash> | skip-folder <loc> <folder> | keep <file_id> | list | remove <override_id>`.

### 1b. Faster verify for dry run / apply
Re-hash sources (and changed keepers) in a thread pool, per-location limits as in `hashing.py`
(`threads_per_root`), while moves and DB writes stay in the main thread, in deterministic order. Behaviour,
statuses, manifest and resume semantics unchanged; existing apply tests must pass unchanged.

### 1c. Restore selected
`restore_actions(plan, action_ids | folder_prefix)` — same checks and logic as `undo_plan` but for a subset;
plan status becomes `partial` if any remain moved, `undone` if none. CLI:
`cottage restore <plan> (--ids 1,2,3 | --folder "<original folder>")`.

### 1d. Empty quarantine (permanent)
`purge_quarantine(plan, location=None, confirm=<plan_id>)`:
- Refuse unless `confirm == plan_id`, plan status is `applied` or `partial`, and every selected action is
  at least `quarantine_days` old (new `[settings] quarantine_days = 7`; tests may pass `min_age_days=0`).
- For each `actions` row with status `moved`: the kept copy (plan keeper of that group; or the current
  keeper after overrides) must still exist with the recorded size; if its mtime changed, re-hash it and
  require the group hash. The quarantined file must exist at `dst`, be inside a `_CO_Quarantine\<plan_id>\`
  folder, and match the recorded size. Only then delete `dst`.
- Status `purged` + message; failures keep `moved` with a message. Write `purge.csv` next to the manifest.
  Prune empty quarantine folders. Print freed bytes per drive.
- CLI: `cottage purge <plan> [--location 001-E] --confirm <plan_id>`.

### 1e. Cancellation
Long engine functions (scan, hash, media, apply, restore, purge) accept an optional
`cancel: threading.Event` and stop cleanly between files (committing what's done; apply leaves a `partial`
plan that resumes). Default `None` keeps CLI behaviour identical.

## 2. Job runner (`cottage/jobs.py`)
- Table `jobs(id, kind, args_json, status queued|running|done|failed|cancelled, started, ended, log_path,
  summary)`. Logs in `data/logs/jobs/<id>.log` (captured stdout/stderr of the engine call).
- One worker thread, FIFO queue, one job at a time; its own writable `connect()` connection.
- Kinds: scan, hash, media, plan(+report), report, dry_run, apply, undo, restore, purge, adjust.
- Cancel sets the Event. On server start, any job left `running` is marked `failed (server stopped)`.

## 3. App changes
- **Security for POSTs**: all state-changing routes are POST, require a per-server-start CSRF token (in a
  hidden field / header; compare with `hmac.compare_digest`), the existing Host check, and an `Origin`
  (if present) of `http://127.0.0.1:<port>` or `http://localhost:<port>`. GET never changes anything.
- **Jobs page** `/jobs`: start scan / hash / media / plan with options (locations multi-select, kinds,
  plan name); live progress by polling `/jobs/<id>/log?since=<offset>` every 2 s; cancel button; history.
- **Plan page**: on draft plans, per group "Skip group", per card "Keep this copy" (only where allowed),
  per folder "Skip folder" (from the folder view and from a card's path); overrides list with remove.
  Buttons **Dry run** and **Apply…**; Apply opens a confirm dialog with file count and GB and the text
  "Files are moved to _CO_Quarantine on the same drive, nothing is deleted"; disabled while a job runs.
- **Quarantine page**: checkboxes on files and folders → **Restore selected**; **Restore all (undo)**;
  **Empty quarantine…** per plan/drive — disabled with "available on <date>" until the waiting period has
  passed; the dialog lists drive, file count, GB, and requires typing the plan id; shows freed space after.
- Dashboard shows the running job and the last 5 jobs.
- Viewer pages must stay fast (Phase A timings) and keep reading through read-only connections; caches
  that depend on plan_items/actions must be invalidated when a job finishes.

## 4. Tests
Temp folders and temp catalogues only; never touch real drives or `data/catalogue.db`.
- Overrides: each op; keep_file role rules incl. reference keeper → reference_dup; refused after apply;
  apply honours skipped; totals recomputed.
- Parallel apply: same results as serial on a multi-group fixture; a modified source is skipped.
- Restore selected by ids and by folder; plan status transitions.
- Purge: refused without confirm / wrong confirm / too young / draft plan; refused when keeper missing or
  changed (mtime changed and hash differs); deletes only quarantine files; never deletes anything outside
  `_CO_Quarantine\<plan_id>`; `purge.csv` written; status `purged`.
- Cancel: apply with cancel set after N files → `partial`, resume completes.
- Jobs: queue order, one at a time, failure captured, cancel, stale `running` → failed on start.
- Web: POST without/with wrong CSRF token → 403; foreign Origin → 403; GET routes never mutate (assert DB
  unchanged); end-to-end: start dry run job via POST, poll to done; apply; restore selected; purge with
  `min_age_days=0` override in test config.
- Full suite passes.
