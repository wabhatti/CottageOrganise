# CottageOrganizer — design spec (Phase 1)

Owner: WR-WK-002 (Windows 11, Python 3.13). Project root: `D:\Apps\CottageOrganizer`.

## Purpose
Catalogue every file on the home machines/NAS once, find exact duplicates by content, and move
redundant copies on *target* locations into a reversible quarantine. Photos/videos get capture-date
metadata so they can later be filed (Phase 3). Nothing is ever deleted by the tool.

## Golden rules (must hold in every module)
1. **Scan is read-only.** Opening files for hashing/metadata only. Never write, rename, touch timestamps.
2. **Reference and protected locations are never modified.** Only files in `role = "target"` locations
   may be moved, and only by `cottage apply` of an approved plan.
3. **No deletion.** `apply` moves duplicates to `<drive root of the file>\_CO_Quarantine\<plan_id>\<location>\<relpath>`
   (same volume → a rename, instant and safe). Every move is logged in the `actions` table and in
   `data\plans\<plan_id>\manifest.csv`. `cottage undo <plan_id>` restores everything.
4. **Verify before move:** immediately before moving a duplicate, re-hash it fully and confirm it equals
   the keeper's full hash, and confirm the keeper still exists with the same size. Otherwise skip + log.
5. **Long paths / odd names:** use `\\?\` prefixed paths (or `\\?\UNC\...`) for file operations; tolerate
   permission errors, broken symlinks, locked files (log to `errors` table, continue).
6. Paths in the DB are stored as `location` + `relpath` (backslash separated, as on disk). Full path =
   `config root + "\\" + relpath`.

## Locations (config/cottage.toml)
Each location: `name`, `root` (UNC or drive path), `role` = `reference` | `target` | `protected`,
optional `exclude` globs (fnmatch, case-insensitive, matched against relpath and against each folder name),
optional `media_reference = true` (preferred keeper for photos/videos), optional
`protected_paths` (relpath prefixes inside a target location whose files behave as role `protected`).
Use `cottage.config.Config.role_of(location, relpath)` everywhere — never read `role` directly.
Global `exclude` list applies to all (Windows, Program Files, $Recycle.Bin, System Volume Information, etc.).

## Data model (SQLite, `data\catalogue.db`, WAL mode) — defined in `cottage/db.py`
- `scans(id, location, started, finished, files_seen, bytes_seen, status)`
- `files(id, location, relpath, name, ext, kind, size, mtime_ns, ctime_ns, first_seen_scan, last_seen_scan,
   missing, partial_hash, full_hash, hashed_mtime_ns)` — UNIQUE(location, relpath)
   - `kind`: image | video | audio | document | spreadsheet | presentation | pdf | archive | sim_input |
     sim_result | code | other — from extension table in config `[kinds]`.
   - `partial_hash` = BLAKE3 of (size as 8 bytes LE + first 64 KiB + last 64 KiB). `full_hash` = BLAKE3 of
     whole file. Hashes are hex strings. A hash is valid only while `hashed_mtime_ns == mtime_ns` and size
     unchanged — rescans must invalidate otherwise.
- `media(file_id PK, capture_dt, date_source, make, model, width, height, duration_s, orientation, raw_json)`
   - `date_source` ∈ EXIF | EXIF-digitized | QuickTime | filename | EXIF-modified | folder | file-mtime
- `errors(id, scan_id, location, relpath, stage, message, at)`
- `plans(id TEXT PK e.g. 20261218-153000, created, scope_json, status draft|applied|undone|partial)`
- `plan_items(plan_id, group_hash, file_id, role keep|dup|reference_dup|protected_dup, reason)`
- `actions(id, plan_id, file_id, src, dst, full_hash, status moved|skipped|restored|failed, message, at)`

## Pipeline
1. `cottage scan [--location NAME ...]` — walk (os.scandir, iterative), upsert `files`, mark unseen rows
   `missing=1`. Progress line every 5 s. No hashing here.
2. `cottage hash [--kinds image,video] [--location ...]` — staged hashing, only where needed:
   a. candidate sizes = sizes (size > 0) that occur in ≥2 files where at least one file is in a
      *target* location (restricted to `--kinds` if given). Zero-byte files ignored.
   b. partial hash for candidates lacking a valid one;
   c. full hash for files whose (size, partial_hash) collides with another file and at least one is target.
   Thread pool (default 4 per location root, configurable) because I/O over SMB is latency-bound.
   Read in 1 MiB chunks. Store results incrementally (commit every ~200 files) so it can resume.
3. `cottage media [--location ...]` — for kind image/video lacking a `media` row: batch ExifTool
   (`-stay_open`, `-json -n -fast2`, tags DateTimeOriginal, CreateDate, ModifyDate, MediaCreateDate,
   TrackCreateDate, Make, Model, ImageWidth, ImageHeight, Orientation, Duration) 200 files per call;
   resolve `capture_dt` with `cottage/dates.py` precedence:
   EXIF DateTimeOriginal → CreateDate(EXIF-digitized) → QuickTime/Media create date (skip 0 / 1904 / 1970)
   → filename patterns (IMG_20150612_..., IMG-20150719-WA0017, VID-..., 2014-04-15 06.57.23, 20151231_211508,
   10092009123 is NOT a date) → EXIF ModifyDate → year folder (relpath segment 19xx/20xx) → file mtime.
   Reject dates < 1975 or > now+1 day. Known WhatsApp rule: `IMG-YYYYMMDD-WA` / `VID-YYYYMMDD-WA` files
   whose EXIF date is ≥ 30 days after the filename date → use filename date, source `filename`.
4. `cottage plan [--kinds ...] [--name ...]` — group full_hash duplicates; choose keeper; write plan rows and
   reports. Keeper rules in order:
   1. a file in a `reference` location (if kind is image/video and a `media_reference` location holds a
      copy, that copy) ;
   2. else a `protected` location copy;
   3. else among targets: path without copy markers (` - Copy`, ` (1)`, `copy of`), then path containing an
      organised-looking folder (config `prefer_path_patterns`), then shortest relpath depth, then oldest mtime,
      then lexical relpath.
   Roles: target copies that are not keeper → `dup` (will move). Extra copies inside reference locations →
   `reference_dup` (report only). Extra copies in protected → `protected_dup` (report only).
5. `cottage report <plan_id>` — `data\plans\<plan_id>\report.html` (self-contained, no external assets) and
   `duplicates.csv`. Summary: bytes reclaimable per target location and per kind; top 50 folders by
   reclaimable bytes; **folder overlap table** (target folders where ≥ 90 % of files by bytes have a copy
   elsewhere); sim_result total bytes per folder (Phase 4 preview, informational).
6. `cottage apply <plan_id> [--dry-run] [--limit N]` — rule 3 & 4; refuses if plan status != draft.
7. `cottage undo <plan_id>` — move back every `moved` action whose dst still exists and src does not.
8. `cottage status` — counts per location, hashed coverage, last scan times.

## Tools (bundled under `tools\`, fetched by `scripts\get_tools.ps1`, git-ignored)
ExifTool (exiftool.org Windows 64-bit zip), FFmpeg/ffprobe (gyan.dev release essentials), Czkawka CLI
(github.com/qarmin/czkawka releases; Phase 3 similar-image/video). `cottage/tools.py` locates them.
Python deps in a project venv `.venv`: blake3, jinja2 (reports), Pillow (tests/fixtures). Keep deps minimal.

## Non-goals for Phase 1
Similar-image detection, renaming/filing photos, writing metadata, document version chains — later phases.
