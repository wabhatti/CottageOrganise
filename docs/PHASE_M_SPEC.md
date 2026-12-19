# Phase M — multimedia tidy-up: build spec

Context: `docs/SPEC.md`, `docs/APP_PLAN.md`, `docs/PHASE_A_SPEC.md`, `docs/PHASE_B_SPEC.md` (all built).
Owner decisions (2026-12-19):
- For photos and videos, **`001-F\Organised_Multimedia\PicsnVids` is the single master** ("media master").
  The NAS is not used for now (Qsync is off; NAS gets synchronised later, outside this phase).
- Photo/video copies on **both PCs** (all WR-WK-002 drives and all WR-WK-001 drives) that duplicate the
  master may be planned for deletion. Other file kinds keep today's roles (WR-WK-002 = reference).
- Junk (forwards, memes, screenshots, downloaded/YouTube-style videos) is reviewed in the app and the owner
  selects what to delete. Local face detection (OpenCV YuNet) is approved to rank "real people" photos.
- Unique photos/videos (no copy in the master) are filed into `PicsnVids\<year>\` by taken date:
  **copy → verify hash → move original to quarantine** (undoable until quarantine is emptied).

Order of work for the owner: (1) junk triage, (2) duplicates vs master on both PCs, (3) filing unique media.

## M1. Role model per kind (engine; safety-critical)
- Location option `enabled = false` → location is ignored by scan, hash, media, plan, triage, filing, and
  plan/triage/filing must not crash on catalogue rows of disabled/unknown locations (treat them as absent).
  Set `enabled = false` on `NAS-Multimedia` in `config/cottage.toml`.
- New config section:
  ```toml
  [media]
  kinds = ["image", "video"]
  master = { location = "001-F", path = "Organised_Multimedia\\PicsnVids" }
  ```
  `Config.role_of(location, relpath, kind=None)`: if `kind` ∈ media.kinds →
  `"media_master"` when under the master path, else `"protected"` if under a location's `protected_paths`
  (other than the master), else `"target"` for **every enabled location** (reference or target).
  Non-media kinds (or kind None) → today's behaviour exactly. Remove `protected_paths` from 001-F (the
  master replaces it). Thread `kind` through every caller (hashing candidates, plan, adjust, apply,
  restore, purge, web). The old `media_reference` flag is superseded by `[media].master`.
- Keeper rule for media groups: a media_master copy if any (shallowest/oldest/lexical as today), else the
  best target copy by today's sort key. Plans never move a media_master copy as a duplicate.
- Duplicates **inside** the master (two master copies, same content): report-only role `master_dup`, listed
  in the plan/report, never moved in this phase.
- Hashing for media: candidates are size-collision groups containing at least one target copy (as today,
  with the new roles), so WR-WK-002 media now gets hashed where it collides.
- All existing tests keep passing; add tests for the new roles incl. "a WR-WK-002 file is target for image
  but reference for document", master never moved, disabled location rows ignored.

## M2. Junk triage (engine + UI)
### Signals (stored per file in a new table `triage(file_id PK, source, score, faces, face_area, reasons,
model_version, at)`; recomputed only if the file's size/mtime changed)
- **source** from path/filename: whatsapp (`IMG-YYYYMMDD-WA####`, `VID-…-WA####`, `\WhatsApp\`), facebook
  (`FB_IMG_`, `\Facebook\`, `received_`), x/twitter (`\Twitter\`, `\X\`, 15-char base64-like names),
  instagram, telegram, tiktok, snapchat, screenshot (`Screenshot`, `Screen Shot`), downloads (`\Downloads\`,
  `\Youtube`, `yt-dlp`/`vidpk`/`YIFY`/`YTS` style names), camera (camera make/model in `media`), other.
- **camera metadata**: make/model present (strong "personal" signal); EXIF DateTimeOriginal present.
- **shape**: screenshot-like (phone screen ratios, exact common screen sizes), very small (< 400 px), GIF.
- **faces** (images, and for videos 3 frames at 10/50/90% via ffmpeg): OpenCV `FaceDetectorYN` with the
  YuNet ONNX model from the official `opencv/opencv_zoo` repo, fetched by `scripts/get_tools.ps1` into
  `tools\models\` with its SHA-256 recorded in `tools\VERSIONS.txt`; `opencv-python-headless` added to
  dependencies. Run on the cached 1024 px thumbnail (reuse `thumbs.py`) — never on the full file twice.
  faces = count of faces with confidence ≥ 0.8; face_area = largest face area / image area.
- **video**: duration, no camera make/model, title-like long filename, web resolutions (e.g. 640×360,
  1280×720 with no camera metadata) → "downloaded".
- **score** 0–100 = likelihood of junk, from a transparent weighted rule list; `reasons` = the human-readable
  rules that fired (shown in the UI). No ML training. Weights in one module-level table, easy to tune.
- Triage covers all enabled-location image/video files on both PCs **including the master folder**.
- Job kind `triage` (locations, kinds, limit), resumable and cancellable, runs ≤ 4 face detections in
  parallel, progress in the job log. Long-path safe. Offline share → skip file, log, continue.

### Cull plans (deleting junk the owner selected)
- New plan type `cull` (column `plans.kind` default 'dedup', additive): items have role `cull`, no keeper.
  Created from the owner's selection in the UI (file ids; identical content collapsed: selecting one
  selects all copies with the same full hash, shown in the UI before confirming).
- Apply moves the selected files to `_CO_Quarantine\<plan_id>\…` exactly like dedup apply (records the
  file's hash at move time; hash computed if missing); restore/undo identical.
- Purge for cull plans: same path/link safety checks, waiting period and typed confirmation, but no keeper
  check (the owner chose deletion); it requires the quarantined file's size and recorded hash (re-hash
  only if size/mtime differ from move time).
- A file in the master may be culled **only** via a cull plan (the only way the app removes a master file).

### Triage UI (`/triage`)
- Tabs: WhatsApp · Facebook · X/Twitter · Other social · Screenshots · Downloaded videos · No people ·
  All. Each tab: thumbnail grid (256 px, lazy), sorted by score desc, with score badge, top reasons,
  faces count, source, path, date, size; videos show a frame and duration.
- Filters: location, folder text, min score, has faces yes/no, year.
- Selection: click to toggle, shift-click range, "select all on page", "select all matching filter"
  (with count and GB shown); a sticky bar shows the selection total. Selection persists across pages
  (server-side draft selection table `triage_selection`, additive).
- "Not junk" marks a file as reviewed-keep (`triage_keep` table) so it drops out of the lists.
- **Create delete plan** → shows count/GB per drive and how many copies were added by identical-content
  collapse → creates a cull plan → the normal plan page: Dry run → Apply → Quarantine → Empty later.
- Same POST security as Phase B (CSRF, Host, Origin). Pages < 2 s on the real catalogue.

## M3. Filing unique media into the master (engine + UI) — built after M1/M2
- Candidates: image/video files on enabled locations, not in the master, with no full-hash match in the
  master (hash them as needed), not in bundle folders, not culled, not marked junk-selected.
- Taken date from `media` (`dates.resolve_capture` order); destination `PicsnVids\<YYYY>\<original name>`;
  name clash with different content → `name (2).ext`; same content already there → it is a duplicate, not
  filed. Files with no reliable date (date_source = mtime/folder-year) go to a "needs a date" list for the
  owner (set year, or leave).
- Filing plan type `file`: per item copy → fsync/close → hash the copy → must equal the source hash → then
  move the source to quarantine (same as apply). Never overwrite; never touch an existing master file.
  Restore removes the copy only if it is unchanged (hash) and puts the source back.
- UI `/filing`: grouped by proposed year, thumbnails, date + source of the date, proposed path; change year,
  exclude, accept per group / all; then Dry run → Apply like other plans.

## Tests (temp folders/catalogues only; never real drives or data/catalogue.db)
M1 roles and keeper rules; disabled location; triage signals on synthetic files (WhatsApp/FB names, EXIF
with/without camera, screenshot sizes); face detection on a generated image with and without a face is
skipped if the model file is absent (and one test uses a real face-free image to assert 0 faces); cull
plan create/apply/restore/purge incl. master file; selection collapse by hash; web POST security; filing
copy-verify-quarantine, clash naming, restore; full suite green.
