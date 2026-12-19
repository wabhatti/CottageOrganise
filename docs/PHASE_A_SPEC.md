# Phase A — read-only viewer: build spec

Context: `docs/SPEC.md` (engine), `docs/APP_PLAN.md` (app plan). Phase A adds a local web viewer over the
existing catalogue. **It changes no user file and writes nothing to the catalogue.**

## Hard rules
1. The web app opens the catalogue **read-only**: `sqlite3.connect(f"file:{db}?mode=ro", uri=True)`, one
   connection per request (or per thread), `timeout=30`. No INSERT/UPDATE/DELETE anywhere in `cottage/web/`.
2. Binds to **127.0.0.1 only**. No `--host` option.
3. Endpoints never accept a filesystem path from the browser. Files are addressed by `file_id` (int),
   `action_id` (int) or `full_hash` (validate: 64 lowercase hex). The server resolves paths from the DB.
4. Source files are only ever opened for reading (thumbnails). Nothing is written outside `data\`.
5. The only writes allowed: the thumbnail cache under `data\thumbs\`.
6. No changes to engine behaviour (scan/hash/media/plan/apply/undo). Allowed engine edits: add
   `ffmpeg_path()` to `tools.py`; add the `serve` subcommand to `cli.py`; optionally move pure read helpers
   out of `report.py` into a shared module **without changing report output** (existing tests must pass).

## Stack
FastAPI + uvicorn (installed in `.venv`), Jinja2 templates (files under `cottage/web/templates/`), one CSS
file and a little vanilla JS under `cottage/web/static/`. No CDN, no Node, no external network requests.
Add `fastapi`, `uvicorn` to `pyproject.toml` dependencies and `httpx` to dev.

## Command
`cottage serve [--port 8765] [--no-browser]` → starts uvicorn on 127.0.0.1:port, opens the default browser
unless `--no-browser`. Ctrl+C stops it.

## Thumbnail service (`cottage/thumbs.py`)
- `thumb_path(full_hash, size) -> Path` where size ∈ {256, 1024}; cache layout
  `data/thumbs/<size>/<h[:2]>/<h>.jpg`; JPEG quality ~82; keep aspect ratio, longest side = size.
- Source selection for a hash: all known copies of that content — `files` rows with that `full_hash`
  (missing=0) **plus** quarantined copies (`actions.dst` where `status='moved'` and `actions.full_hash` = h).
  Try in this order, first that exists wins: locations whose root is a local drive letter (WR-WK-002),
  then `\\wr-wk-001\...` roots and quarantine dsts, then the NAS (`media_reference` location) last (slowest).
  Use `long_path()` from `config.py` when opening.
- Files without a full hash (single copies) are addressed by `file_id`: `/thumb/file/{file_id}` with cache
  key `f"id{file_id}-{size}-{mtime_ns}"`.
- Images (jpg, jpeg, png, gif, bmp, tif, tiff, webp): Pillow, `ImageOps.exif_transpose`, `draft()` for
  JPEG speed, convert to RGB.
- RAW / HEIC / anything Pillow cannot open: ExifTool `-b -PreviewImage`, then `-JpgFromRaw`, then
  `-ThumbnailImage` (subprocess, `CREATE_NO_WINDOW`, timeout 20 s), then Pillow on those bytes.
- Video: `ffmpeg -v error -ss <t> -i <src> -frames:v 1 -vf scale=<size>:-2 -f image2pipe -vcodec mjpeg pipe:1`
  with t = 1 s (or 0 if the video is shorter / fails), timeout 30 s, `CREATE_NO_WINDOW`.
- Failure → remember it (a `.fail` marker next to where the jpg would be) and serve a neutral SVG
  placeholder that shows the kind ("video", "image", "?"). Delete markers older than 7 days on retry.
- Concurrency: at most 4 generations at once (semaphore); a per-hash lock so the same thumb is never made
  twice concurrently. Served with `Cache-Control: max-age=86400`.

## Pages
Shared layout: top bar with **Dashboard · Plans · Quarantine**, footer showing catalogue path and
"read-only". Clean, light, readable; sizes in GB/MB; dates as `YYYY-MM-DD HH:MM`.

1. `/` **Dashboard**
   - Locations table: name, role (reference/target), root, files, GB, last scan time + status, error count
     (same numbers as `cottage status`).
   - Plans list: id, name, status, created, groups, dup files, GB reclaimable (from `plans.scope_json`).
   - Quarantine summary: per plan × target drive → files still quarantined (`actions.status='moved'`), GB,
     age in days since apply. Link to quarantine page.
2. `/plans/{plan_id}` **Plan review**
   - Summary cards (same as report.html headline) + table by location + by kind.
   - Filters (GET params, form at top): location (target), kind, folder text (substring of any member's
     path, case-insensitive), min size MB, role shown (dup / bundle_skip / protected_dup / reference_dup /
     all). Sort: reclaimable bytes desc (default), size desc, path.
   - Groups paginated, 40 per page, with page links and total count.
   - Each group: a row of cards. First the **kept copy** (green border), then the others, each with: lazy
     `<img loading="lazy">` thumbnail (256), role badge (dup = red "to quarantine"/"quarantined" if an
     action moved it; bundle_skip = grey "left in place"; protected_dup / reference_dup = blue "report
     only"), location, full path (wrapping, small mono), size, capture date + date source (from `media`),
     video duration. A "copy path" button (clipboard JS).
   - Clicking a thumbnail opens a lightbox with the 1024 version and full metadata.
3. `/plans/{plan_id}/folders` — top 50 target folders by reclaimable bytes and the ≥90% overlap folder list
   (same numbers as report.html; reuse/refactor the report code, don't duplicate logic).
4. `/quarantine` and `/quarantine/{plan_id}` — per plan: per drive totals; then a folder browser of the
   quarantined files (`actions` rows with status 'moved'): navigate by original folder path
   (breadcrumbs), show subfolders with counts/GB and files as a thumbnail grid (thumb by `full_hash`),
   each with original path, quarantine path, size, and the kept copy's path (from plan_items keep in same
   group). Paginated 100 per page. Read-only: no restore button in Phase A.

## Performance
The real catalogue has 1.7 M files and a plan with 21.5 k groups / 49 k items. Every page must render in
< 2 s on it. Use SQL with the existing indexes (`ix_plan_items_group`, `ix_actions_plan`, `ix_files_full`);
add **no** indexes from the web app (read-only). Compute per-group reclaimable bytes in one grouped query
and cache per plan in memory (plans are immutable once created; actions can change — don't cache those).

## Tests (`tests/test_web.py`, `tests/test_thumbs.py`)
Temporary catalogue and temp folders only (pattern: `tests/test_plan_apply.py` fixture); never touch real
drives or `data/catalogue.db`. Use FastAPI `TestClient`.
- All pages return 200 for a plan built with `make_plan`, including after `apply_plan` (quarantine page
  lists moved files) and with filters/pagination.
- Thumb for a real JPEG (made with Pillow, with EXIF orientation 6 → output is rotated) and for a tiny
  video generated with the bundled ffmpeg (`-f lavfi -i testsrc=duration=2:size=320x240:rate=10`); skip the
  video test if ffmpeg is missing. Second request is served from cache (generator not called again).
- Corrupt image → placeholder SVG and a `.fail` marker; invalid hash → 404/422; unknown file_id → 404.
- The app's DB connection rejects writes (assert an INSERT raises `sqlite3.OperationalError`).
- Full suite (`.venv\Scripts\python -m pytest -q`) passes.
