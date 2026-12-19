# CottageOrganizer - User Guide

## 1. What it does, and the safety rules

CottageOrganizer finds files that exist in more than one place, shows them side by side with thumbnails, and moves the extra copies out of the way so you can reclaim disk space.

- **Reference copies are never touched.** Locations with the role `reference` (this PC's drives and the NAS) are only read. Folders marked protected are reported on, never changed.
- **Duplicates are moved, not deleted.** Extra copies on target drives go to a `_CO_Quarantine` folder on the same drive (so the move is instant and uses no extra space).
- **Each file is re-checked just before it moves.** If it changed since the scan, it is skipped.
- **Nothing is deleted until you press Empty quarantine.** That is a separate step, allowed only after a waiting period (7 days by default, counted from when the last file on that drive was moved). Until then you can put everything back.

## 2. Starting and stopping

1. Open a PowerShell or Command window and run:
   `D:\Apps\CottageOrganizer\.venv\Scripts\cottage.exe serve`
2. Your browser opens at **http://127.0.0.1:8765**. Leave the window open while you work.
3. To stop, click that window and press **Ctrl+C**.

The app only answers on this PC. It cannot be reached from the network. Add `--no-browser` to start without opening a page, or `--port 9000` to use another port.

## 3. The normal workflow

The top bar has four pages: **Dashboard** (overview), **Plans**, **Quarantine**, **Jobs**. Pages only display things; every change runs as a job. One job runs at a time and the others queue. While a job runs, a banner shows it and Apply, restore and Empty quarantine are switched off.

**Step 1 - Jobs page: prepare the catalogue.** Run these in order. Leaving Locations empty means all locations.
1. **Scan** (Start scan): lists every file. Read-only.
2. **Hash** (Start hashing): fingerprints possible duplicates. Pick **Kinds** (for example image and video) to limit the work, or leave empty for all.
3. **Media dates** (Read photo/video metadata): reads capture dates and sizes of photos and videos.
4. **Build plan** (Build plan + report): choose Kinds, optionally type a **Plan name**. Nothing is moved; this only decides what would be.

Click a job number to watch its log. **Cancel** stops it at the next safe point.

**Step 2 - Plans page: review the plan.** Open your plan. The cards at the top give the totals: duplicate groups, dup files (to quarantine), GB reclaimable, reference and protected dups (report only), and files left in app/help folders.

Each group shows one **kept copy** and its duplicates, with thumbnails. Click a thumbnail to enlarge it and see its details; **copy path** copies the file path. Badges:
- green **kept copy** - the one that stays
- red **to quarantine** (later **quarantined**) - will be / has been moved
- blue **report only** - a duplicate in a reference or protected location; never moved
- grey **left in place** - inside a software/help folder (see `bundle_paths`); never moved
- grey **skipped (adjusted)** - you excluded it

Filters (then click **Apply** beside them; **reset** clears): Location, Kind, Folder text, Min size MB, Role, and Sort (reclaimable, size, path).

While the plan is still a draft (nothing applied yet) you can adjust it:
- **Keep this copy** - make this file the kept one instead.
- **Skip group** - move no copy of this group.
- **Skip folder** - leave every duplicate in that folder and below. The **folders & overlap** link lists the biggest folders and folders that are 90% or more duplicate, each with a Skip folder button.
- Adjustments are listed under **Adjustments**; click **remove** to undo one.

**Step 3 - Dry run.** Click **Dry run** on the plan. It goes through the motions without moving anything; check the job log for problems.

**Step 4 - Apply.** Click **Apply...**, read the file count and size, then **Apply**. Files are moved to quarantine. Large plans take a while; if interrupted the plan shows `partial` and you can apply again to finish.

**Step 5 - Check the Quarantine page.** Open the plan to browse by original folder, with thumbnails, original path, quarantine path and kept copy. If something is wrong:
- **Restore selected** - tick files and/or folders, then click it.
- **Restore all (undo)** - puts back everything from that plan.

**Step 6 - Empty quarantine (permanent).** Once the waiting period is over, the **Empty quarantine...** button for each drive becomes active (before then it shows the date it becomes available). Click it, then type the plan id exactly to enable **Delete permanently**. This cannot be undone. A file whose kept copy is missing or changed is left alone.

### Photos and videos: junk triage (Phase M)

For photos and videos, `001-F\Organised_Multimedia\PicsnVids` is the single master: a copy anywhere else on either PC (WR-WK-002 included) can be planned as a duplicate, and a master copy is always the one kept. Other file kinds keep the old roles. The NAS is switched off (`enabled = false`) for now.

1. **Jobs -> Junk triage** (optionally pick locations and a limit). It reads each photo once, finds faces on its thumbnail and gives every photo/video a junk score 0-100 with the reasons. It can be stopped and resumed. Run **Media dates** first for better scores.
2. **Triage** page: tabs WhatsApp, Facebook, X/Twitter, Other social, Screenshots, Downloaded videos, No people, All. Click pictures to select them (shift-click for a range), or **Select all on page / all matching**. The selection is kept while you move between pages and tabs. **not junk** hides a picture from the lists (see the *Not junk* tab to undo).
3. **Create delete plan...** shows the files and GB per drive, including identical copies elsewhere that are added automatically. Creating it makes a draft *delete (cull)* plan: then **Dry run -> Apply** on the plan page (files go to `_CO_Quarantine`), and **Empty quarantine** after the waiting period, exactly as for duplicates. A delete plan is the only way the app removes a file from PicsnVids.

## 4. Changing settings

Edit `D:\Apps\CottageOrganizer\config\cottage.toml` in Notepad, save, then stop and restart the app.

- **Add a drive or location:** copy an existing `[[location]]` block and set `name`, `root` (for example `"H:\\"` or `"\\\\server\\share"`; double the backslashes) and `role` (`"reference"` = never touched, `"target"` = duplicates may be quarantined).
- **Protect a folder:** inside that location's block add `protected_paths = ["Folder\\Sub"]` (path relative to the location root). Duplicates there are reported, never moved.
- **Software folder pattern:** add to `bundle_paths` under `[settings]`, for example `"*mytool*\\*"`. Duplicates inside matching paths are left in place.
- **Waiting period:** change `quarantine_days = 7` under `[settings]`.
- **Switch a location off:** add `enabled = false` to its block (it is then ignored everywhere).
- **Photo/video master:** `[media]` section, `master = { location = "001-F", path = "Organised_Multimedia\\PicsnVids" }`.

## 5. Command-line equivalents

Run as `D:\Apps\CottageOrganizer\.venv\Scripts\cottage.exe <command>`. Add `--help` to any command.

| Command | What it does |
|---|---|
| `scan [--location A,B]` | Catalogue files (read-only) |
| `hash [--location A,B] [--kinds image,video]` | Fingerprint duplicate candidates |
| `media [--location A,B]` | Read photo/video dates |
| `plan [--kinds ...] [--name "label"]` | Build a plan (moves nothing) |
| `report <plan_id>` | Write HTML + CSV report |
| `adjust <plan_id> skip-group / skip-folder / keep / list / remove` | Adjust a draft plan |
| `apply <plan_id> [--dry-run] [--limit N]` | Move duplicates to quarantine |
| `undo <plan_id>` | Restore everything the plan moved |
| `restore <plan_id> [--ids ...] [--folder PATH]` | Restore selected files or a folder |
| `purge <plan_id> --confirm <plan_id> [--location 001-E]` | Empty quarantine (permanent) |
| `triage [--location A,B] [--kinds image,video] [--limit N] [--no-faces]` | Score photos/videos as likely junk |
| `cull [--ids 1,2,3] [--name "label"]` | Build a delete plan from ids or the Triage selection |
| `status` | Catalogue summary |
| `serve [--port N] [--no-browser]` | Start the web app |

## 6. Troubleshooting

- **Port already in use:** the app may already be running (look for another window or browser tab at 127.0.0.1:8765), or start on another port with `serve --port 8766` and browse to that address.
- **Thumbnails slow at first:** each thumbnail is made once and cached in `data\thumbs`, so later visits are fast. Thumbnails of files on the NAS or network shares are slower to start.
- **A share is offline:** scans and plans for that location will log errors and skip it. Switch the share on, check it opens in Explorer, then run the job again. Dashboard shows Errors per location.
- **Logs:** `data\logs` (general) and `data\logs\jobs` (one log per job; also visible on the job page).
- **Plan reports:** `data\plans\<plan id>` (HTML and CSV).
