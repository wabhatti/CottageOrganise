# CottageOrganizer app — plan (draft for agreement)

Status: **draft, 2026-12-19**. Nothing here is built yet. The engine (`cottage` CLI: scan → hash → media →
plan → apply/undo) is built and proven: first run moved 16,681 duplicates (280 GB) to quarantine, 0 failures.

## 1. What the app is for

A screen on top of the existing engine so you can **see** what it found (thumbnails, kept copy next to
its duplicates), **adjust** the plan (keep this, skip that folder), and **run** the steps (scan, plan,
dry run, apply, undo, empty quarantine) without the command line.

The golden rules of the engine do not change:
- Scans are read-only. Reference (WR-WK-002, NAS) and protected paths are never modified.
- Nothing is deleted except by **Empty quarantine**, which is a separate, explicit, confirmed step.
- Every move is re-verified (hash) right before it happens, logged, and can be undone.

## 2. Form and technology

| Choice | Proposal | Why |
|---|---|---|
| Kind of app | Local web app, opened in your browser | Rich thumbnail grids are easy; no installer; reuses the Python engine directly |
| Runs on | WR-WK-002, from `D:\Apps\CottageOrganizer` | Where the catalogue and tools live |
| Listens on | `127.0.0.1` only (this PC) | Nothing exposed on the network; no login needed |
| Start | Desktop shortcut → `cottage serve` → opens the browser | One click |
| Backend | Python: FastAPI + the existing `cottage` package | Same code the CLI uses, so same safety checks |
| Front end | Server-rendered pages + htmx (small JS) | No Node build chain to maintain |
| Thumbnails | Pillow for photos, ffmpeg frame for videos, ExifTool preview for RAW/HEIC; cached in `data\thumbs` by file hash | A thumbnail is made once per unique file, shared by all its copies |

## 3. Screens

1. **Dashboard** — locations with last scan, files, size, errors; reclaimable space per WR-WK-001 drive;
   quarantine size per drive and how many days it has been there; running job.
2. **Jobs** — start scan / hash / media read / build plan with options (locations, kinds); live progress
   and log; cancel at a safe point. One job at a time.
3. **Plan review** (main screen)
   - Summary cards and per-drive / per-folder totals (same numbers as today's report).
   - Duplicate groups as rows: **kept copy thumbnail + path + why kept**, then each duplicate with
     thumbnail, path, date, size. Videos show a frame and duration.
   - Filters: drive, folder, kind, size, date, role (dup / left in place / protected / reference).
   - Adjust: *skip this group*, *skip this whole folder*, *keep this copy instead* (only allowed between
     copies the rules permit), *add folder to software list*. Adjustments are saved with the plan.
   - Folder view: folders that are ≥ 90% duplicate, two folders side by side.
   - Buttons: **Dry run** → shows result → **Apply** (asks for confirmation with file count and GB).
4. **Quarantine** — per plan and drive: size, age, browse with thumbnails; **Restore selected**,
   **Restore all (undo)**; **Empty** (permanent): only for plans older than a waiting period (default
   7 days), shows exactly what will be deleted, requires typing the plan id.
5. **Settings** — locations and roles, protected paths, software folder list, excludes; edits
   `config\cottage.toml` with validation and a backup of the previous file.
6. **Photo dates** *(later phase)* — the problems found in PicsnVids (WhatsApp files in the wrong year,
   reset camera clocks, no date): proposed date and year folder per file, approve in bulk, written with
   ExifTool to the NAS master (Qsync carries it to the mirror).

## 4. Engine changes the app needs

- **Plan adjustments**: table of skipped groups/folders and keeper overrides; apply honours them.
- **Faster dry run / apply**: re-hash in parallel per drive (today's dry run took 74 min single-threaded).
- **Restore selected** and **empty quarantine** commands (CLI too), with an audit log.
- **Job runner**: background thread, progress events, safe cancel, one job at a time.
- **Thumbnail service** with cache and a size cap.

## 5. Phases

| Phase | Delivers | Changes files? |
|---|---|---|
| **A. Viewer** | Dashboard, plan review with thumbnails, quarantine browser (read-only) | No |
| **B. Control** | Jobs screen, plan adjustments, dry run / apply / undo / restore, empty quarantine | Yes, via engine |
| **C. All file types** | Dedup for documents, Excel, PowerPoint, PDFs, archives; sim-results savings report | Yes, via engine |
| **D. Photos** | Date fixes and year-folder filing; near-duplicate photos (Czkawka) | Yes, NAS master |
| **E. Routine** | Inbox folder + scheduled scan/plan, email-free summary on the dashboard | Report only unless approved |

Each phase ends with a demo on real data and your sign-off before the next.

## 6. Build approach

Orchestrated as before: I write the API contract and screens spec per phase, Sonnet sub-agents build the
pieces (backend routes, thumbnail service, pages), I review, test against the real catalogue, and fix.
Tests: existing 60 engine tests plus API tests on a temporary catalogue; no test touches real drives.

## 7. Decisions for you (proposed defaults)

1. Local web app in the browser, this PC only — **yes**.
2. Quarantine waiting period before *Empty* is allowed — **7 days**.
3. Start with Phase A (read-only viewer), so you can look through today's quarantine with thumbnails
   before emptying it — **yes**.
