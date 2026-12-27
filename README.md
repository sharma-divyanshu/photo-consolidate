# photo_consolidate

Turns a messy photo/video backup into one clean, deduplicated library sorted by
date. It can also import new photos straight from a phone or camera, and sift
the screenshots, memes and documents out of the library.

It runs entirely on your own computer, as a desktop app or from the command
line.

## Features

- **Import from a phone or camera.** Plug in a phone and copy across only the
  photos and videos you don't already have. A replacement for importing with the
  Windows Photos app. Phones need Windows; SD cards and cameras that show up as
  a drive work everywhere.
- **One library, sorted by date.** Everything is filed into `YYYY/MM/` folders,
  dated from EXIF, then the filename, then the file's own timestamp.
- **Or in its original folders.** Leave every photo in the folder it was found
  in, and browse by year and month in the gallery instead.
- **Duplicates collapsed by content, not name.** It catches identical files, the
  same image re-saved with different metadata, and same-named copies that look
  the same. The best copy of each is kept.
- **Near-duplicate review.** Resized, recompressed and lightly cropped copies
  are listed side by side for you to judge.
- **Non-photo separator** *(optional)*. A classifier that runs on your machine
  moves screenshots, memes, documents and receipts into their own folder, and
  anything it is unsure about into a review folder.
- **Gallery.** Browse the source, the library, the last import, duplicates and
  anything pending, with thumbnails, search and grouping by folder.
- **Live Photos and sidecars stay together** with the picture they belong to.
- **Careful by default.** Every action shows a plan first, copies are verified,
  existing files are never overwritten, and an audit checks that every photo is
  accounted for. Interrupted runs pick up where they stopped.

## Quick start

1. **Install and open the app.**
   Windows: double-click `PhotoLibrary.bat`.
   macOS / Linux:
   ```
   python -m pip install -r requirements.txt -r requirements-ui.txt
   python photo_ui.py
   ```
2. **Settings** → pick a **Source** (your backup; it is never written to) and an
   **Output** (a new folder, ideally on a different drive).
3. **Dedup & consolidate** → read the plan → **Confirm**.
4. *Optional, whenever you plug your phone in:* **Import from device** → read
   the plan → **Import**. Pick the phone (or a camera card) once, in Settings.
   See [Importing from a phone or camera](#importing-from-a-phone-or-camera).
5. *Optional:* **Split non-photos** → read the plan → **Confirm**. This needs
   the classifier: `PhotoLibrary.bat --classify`, or
   `pip install -r requirements-classify.txt` (~2.5 GB). The first run also
   downloads the model, about 4.2 GB.

Nothing is written until you confirm. The same from the command line:

```
python photo_consolidate.py run -i E:\PhotoBackup -o D:\Photos           # plan only
python photo_consolidate.py run -i E:\PhotoBackup -o D:\Photos --apply   # copy
python photo_consolidate.py import -o D:\Photos --device-path F:\DCIM --to-library            # plan only
python photo_consolidate.py import -o D:\Photos --device-path F:\DCIM --to-library --apply    # import
python clean_library.py -i D:\Photos --nonphoto-dir D:\NonPhotos --review-dir D:\Review          # plan only
python clean_library.py -i D:\Photos --nonphoto-dir D:\NonPhotos --review-dir D:\Review --apply  # move
```

## What it does

1. **Copies** every photo and video from Source into `Output/YYYY/MM/`, dated
   from EXIF, then the filename, then the file's timestamp. Files with no
   usable date go to `Output/unclassified/<their original folder>/`. With
   [Keep original folders](#keeping-the-original-folders) on, everything stays
   in the folders it had in Source instead.
2. **Drops duplicates** across the whole backup — identical files, and the same
   image re-saved with different metadata — keeping the best copy of each.
3. **Reports near-duplicates** (resized or recompressed copies) for you to
   review. It never deletes them.
4. **Audits** that every photo and video ended up somewhere accounted for.
5. **Splits out non-photos** *(optional)* — screenshots, memes, documents,
   receipts and the like are moved out of the library; anything it is unsure
   about goes to a review folder instead.

What it never does: write to Source (except to add new files under
the Import into folder when you import into Source), write to a phone or camera,
delete anything from Output, overwrite a file, or write anything without
`--apply` / a confirm click.

## Which folders each action needs

| action | Source | Output | Non-photo / Review |
|---|---|---|---|
| Plan a consolidate (`scan`, `plan`, `run`) | must exist | created if missing | – |
| Confirm the copy (`apply --apply`) | only while files are left to copy | must already be a library | – |
| Audit, Near duplicates | not used | must already be a library | – |
| Split non-photos (`clean_library.py`) | not used | must exist | at least one, to apply |
| Import from device (`import`) | only for *Into Source* | created if missing | – |

So once the copy is done you can unplug the backup drive and still audit,
review near-duplicates and split non-photos. An action is only refused over a
folder it actually uses.

---

# Details

The rest of this file is reference: how each step works and why.

## Install

On Windows, double-click **`PhotoLibrary.bat`** and answer the prompts. It finds
a Python 3.10+, offers to install one if there is none, builds a virtualenv in
`.venv` beside it, installs the dependencies and opens the app. It is also the
normal way to launch afterwards: once set up, it goes straight to the app, and
only reinstalls when a requirements file has actually changed.

```
PhotoLibrary.bat --classify     add the non-photo classifier (~2.5 GB) later
PhotoLibrary.bat --reinstall    discard .venv and build it again
```

Anything else it does not recognise is passed to `photo_ui.py`, so
`PhotoLibrary.bat --browser` works.

By hand, or on macOS and Linux:

```
python -m pip install -r requirements.txt            # the consolidator
python -m pip install -r requirements-ui.txt         # + the desktop app
python -m pip install -r requirements-classify.txt   # + clean_library.py
```

Python 3.10+. Every dependency is optional in the sense that the script starts
without them and tells you what it lost (no Pillow means no EXIF dates, etc.).
The classifier's dependencies (torch, transformers, opencv) are kept in a
separate file because they are large and the consolidator never imports them —
`PhotoLibrary.bat` asks once, when it first builds the virtualenv, rather than
making everyone pay for them.

## The app

```
python photo_ui.py
```

or double-click `PhotoLibrary.bat` on Windows (which sets everything up on
first run — see Install), `PhotoLibrary.command` on macOS. On either platform
there is a nicer thing to click — see [The icon](#the-icon).

A desktop window over a local server bound to `127.0.0.1`. It opens with the
Settings page if the directories are not configured yet; **Browse** uses the real
OS folder picker. `--browser` opens a browser tab instead, which keeps the app
usable if a WebView backend is missing.

**Gallery** lists every picture and video in whichever folder you pick on the
left. **Imported** shows what the most recent import from a phone or camera
brought in. The sidebar is in two sections, one per half of the tool. *Deduplicate &
copy* is everything that pass knows about: Source, the Deduplicated tree,
Duplicates (each dropped file against the copy that was kept), Near duplicates,
**Pending copy/move** — everything a confirm would carry out — and the files
that were left alone. *Split non-photos & move* is what the classifier decided:
Non-photos, and **Manual review**, the pile it wants a person to settle.

There is no Unclassified view: undated files are filed into an `unclassified/`
folder inside the library, so **Group by folder** over Deduplicated already
shows them, in the place they actually are.

Thumbnails are generated as they scroll into view and cached, so a 500k-file
folder opens as fast as a small one. Clicking a file opens it full size, with
its dates, dimensions and — for a duplicate — what it duplicates. The left and
right arrow keys step through the grid from there without closing it, and the
grid scrolls along underneath, so closing it leaves you where you got to.

**Group by folder** turns the grid into a directory tree: one row per folder
with a running count, expanding to the photos that sit directly in it, and
**Expand all** / **Collapse all** to work through a library one folder at a
time. A folder is the one the gallery shows a file in — the date folder it was
consolidated into for Deduplicated and Pending copy/move, and the
folder it was found in for Source, Duplicates and the rest. Directories that hold nothing but
one another are drawn as a single row, and a folder's thumbnails are only
fetched once you scroll to it, so expanding everything stays cheap.

**Group by date** draws the same tree by year and month, whichever way the
library is laid out on disk. It goes by the date the photo itself gives: EXIF,
the video's own date, or one in the filename. A photo with only a file timestamp
to go on, or nothing at all, is listed under **Date uncertain** instead of under
a month that may just be when it was copied. Dates are read by the first Dedup &
consolidate plan, so after a bare scan everything is still uncertain. Live
Photo videos sit with their stills. Non-photos, Manual review and Near
duplicates have no dates and stay grouped by folder.

**Actions** run the same command line the rest of this README describes; the
window shows the exact command it ran. Anything that writes is two steps:

1. Press **Dedup & consolidate** and it plans, reading only. You get the counts —
   files to copy, duplicates collapsed, GiB saved, how many end up unclassified.
2. Nothing is written until you press the confirm button in that dialog.

**Split non-photos** works the same way. Progress is live, one job runs at a
time, and closing the window does not stop a running job — reopening reattaches
to it.

## Command line

```
python photo_consolidate.py run  -i E:\PhotoBackup -o D:\Photos          # plan only
python photo_consolidate.py run  -i E:\PhotoBackup -o D:\Photos --apply  # copy
python photo_consolidate.py audit      -o D:\Photos                      # verify
python photo_consolidate.py near-dupes -o D:\Photos                      # later
```

Phases can also be run one at a time — `scan`, `plan`, `apply`, `audit` — each
writing its state into `D:\Photos\.photo_consolidate.sqlite`. The intended
workflow on a large library is:

1. `scan` + `plan` — nothing is read from the source destructively and nothing
   is written *to the source*, but the manifest and the `report_*` files are
   written into the output directory. Read `report_summary.txt` and
   `report_plan.csv` and decide if you like the plan.
2. `apply --apply` — the only step that copies image data.
3. `audit` — checks every picture and video is accounted for (see below).
4. `near-dupes` whenever you feel like reviewing near-duplicates.

Any phase can be interrupted and re-run; it resumes rather than restarting, and
re-running the whole thing after adding files to the source only processes what
changed.

### Options

| flag | meaning |
|---|---|
| `--apply` | actually write files (default is a dry run) |
| `--workers N` | parallel readers. **Default 2** — right for a spinning USB drive, where more threads cause seek thrashing. Use 8+ on an SSD. |
| `--keep-folders` | keep the folders files were found in instead of sorting into `YYYY/MM/`. See [below](#keeping-the-original-folders). |
| `--no-verify` | skip re-reading each copied file to confirm its hash. Roughly halves write-phase I/O; also removes the only check that catches a failing drive. |
| `--deep-pixel` | tier-2 dedup also fully decodes non-JPEG/PNG pictures. Slow. |
| `--no-name-match` | do not collapse same-named pictures that also look the same (tier 3). |
| `--no-live-pairs` | do not keep Live Photo `.MOV` halves with their stills |
| `--recheck` | discard every cached hash and recompute from scratch |
| `--distance N` | `near-dupes` perceptual distance, default 8 |

`import` takes `--apply`, `--keep-folders` and `--no-live-pairs` from the table above, and:

| flag | meaning |
|---|---|
| `--to-library` | file new photos into the library by date |
| `--to-source` | copy new photos into Source; needs `-i` |
| `--source-subdir DIR` | the folder inside Source that `--to-source` copies into (default `Source/<device name>`) |
| `--flat` | with `--to-source`, no subfolders: every file goes straight into that folder |
| `--device-path PATH` | the folder to import from: a drive path, or a path on the phone when `--device-id` is given |
| `--device-id ID` | the phone to read, as Windows names it. Easiest to pick in the app, which shows the command it ran |
| `--device-name NAME` | the name the device is remembered by |

Exit code is non-zero if anything was logged to `report_errors.csv` **or** if
the audit found a file it could not account for.

`apply` takes its source from the manifest when `-i` is left out, and only
needs it to be reachable if there are still files to copy. `audit` and
`near-dupes` never read the source and refuse an `-o` that is not a library,
rather than creating an empty one and reporting all clear.

## Output

```
D:\Photos\
├─ 2019\07\IMG_0042.jpg
│         \VID_20190714.mp4
├─ unclassified\
│   ├─ Camera Uploads\...
│   ├─ Camera Uploads_a3f9c1\...   <- a different source folder, same name
│   └─ _root\...                   <- undated files from the input root
├─ .photo_consolidate.sqlite
└─ report_*.csv, report_summary.txt
```

## Keeping the original folders

Some photos have no date that can be recovered. The file's own timestamp is then
the last thing to go on, and it is often just the day the file was copied, which
files the photo under the wrong month. **Settings → Consolidation → Keep original
folders** (`--keep-folders`) leaves dates out of it:

```
Source\Trips\Goa\IMG_0042.jpg   ->   D:\Photos\Trips\Goa\IMG_0042.jpg
```

- `unclassified/` is not used; undated files stay in their folder like the rest.
- Duplicates still collapse to one copy, which stays in its own folder. A photo
  that was in two folders is therefore found in only one of them;
  `report_duplicates.csv` says which. Between equally good copies, one outside
  backup-style folders is [preferred](#which-copy-survives).
- An import into the library goes under `<device name>/<folders on the device>/`,
  or, when it also goes into Source, at the same path as the Source copy.
- Folder paths are kept however deep they are. Past 240 characters in all, the
  file name is shortened, to no less than 16 characters.
- It affects files not copied yet, from the next plan on. Files already in the
  library are never moved, so to have all of it in the original folders,
  consolidate into a new Output folder.

To browse by date, use **Group by date** in the gallery.

## How a date is chosen

In order, first hit wins:

1. EXIF `DateTimeOriginal`
2. EXIF `DateTimeDigitized` / `DateTime` (video: QuickTime/MP4 container date)
3. a date parsed out of the filename (`IMG_20180412_101500`, `2018-04-12`,
   `IMG-20190303-WA0001`, ...)
4. filesystem mtime
5. otherwise → `unclassified/`

"Earliest wins" applies *within* the EXIF tier only. **Any candidate outside
1990-01-01 → today is discarded rather than used** — backup drives are full of
1970 and 1980 epoch dates, and trusting them scatters real photos into
nonexistent years. `report_unclassified.csv` records, per file, which sources
were tried and why each failed.

## How duplicates are found

Three tiers, run globally across the whole library — not per folder.
Filenames play no part in tiers 1 and 2: same-name-different-content is a
*collision* (renamed), and different-name-same-content is a *duplicate*
(collapsed). Tier 3 is the one place a name counts, and only as half the
evidence.

**Tier 1 — identical bytes.** SHA-256. Auto-collapsed.

Pruned hard: two files can only be byte-identical if their sizes match, so a
metadata-only pass buckets by size and any file with a library-unique size is
never read at all. Files sharing a size get a first-64KB + last-64KB
fingerprint, and only those whose fingerprints also collide get a full read.

**Tier 2 — same image, different metadata.** Catches copies that were re-saved
with EXIF stripped or edited (Google Takeout re-exports, WhatsApp, backup tools).
Auto-collapsed.

Implementation note: rather than decoding every picture in the library, this
hashes the *compressed image payload* — for JPEG, every segment except `APPn`
and `COM` plus all entropy-coded scan data **up to the EOI marker**; for PNG,
the `IHDR`/`PLTE`/`IDAT` chunks. A metadata rewrite does not touch any of that,
so payload-identical is equivalent to pixel-identical for this purpose, at a
fraction of the cost. It is pruned further by a header-only prefilter —
dimensions plus compressed payload length — so the full read only happens inside
small candidate buckets. `--deep-pixel` adds true decoded-pixel hashing for
other formats, hashing every frame so two animations sharing an opening frame
are not mistaken for one another.

Stopping at EOI rather than end-of-file matters: gallery apps, messengers and
backup tools routinely append bytes after it, and hashing to EOF made a padded
copy look like a different image.

**A partly-read file never produces a tier-2 key.** A PNG truncated inside its
first `IDAT`, or a JPEG truncated to an empty scan, is rejected outright rather
than hashed on the header it did manage to parse — otherwise any two damaged
files sharing dimensions collapse into one and a real image is dropped. Damaged
files are common on the kind of drive this tool exists to clean up.

Identity is only ever settled by a full SHA-256. The cheap first/last-64KB
fingerprint decides what to *read*, never what to *merge*.

**Tier 3 — same look.** Resized or recompressed copies share no bytes with
their original, so tiers 1 and 2 cannot see them. It comes in two strengths.

*Same name and same look — auto-collapsed, during `plan`.* Looks alone are not
safe to act on (two frames of a burst look as alike as a picture and its
re-save), so the file name is required as well. Two pictures are compared when
their names match — ignoring case, extension and punctuation — or when one name
contains the other as whole words: `IMG_1234.jpg` matches `IMG_1234 (1).jpg`,
`IMG_1234_a1b2c3.jpg` and `Copy of IMG_1234.jpg`, but not `IMG_12345.jpg`.
Names under 4 characters, or found inside more than 50 other names (`photo`,
`img`), link nothing. Matched pairs are collapsed when dHash *and* pHash are
both within `--distance`, aspect ratios agree within 1%, and they do not carry
two different EXIF capture times. The keeper is the larger, better-dated copy.
Only name-matched pictures are decoded, so this costs little; `--no-name-match`
turns it off. Videos and RAW files are not covered.

This is the tier that can be wrong: a phone that names shots taken in the same
second `X.jpg` and `X(0).jpg` gives two near-identical frames matching names
and the same capture time, and those will be collapsed into one. Every such decision
is listed with `tier` 3 in `report_duplicates.csv` and in the gallery's
Duplicates view — worth a look before `--apply`.

*Same look, unrelated names — near-duplicates.* Lightly cropped copies too.
**Report only — this never deletes anything.** dHash + pHash, grouped when
either is within `--distance` and aspect ratios agree within 1%. It is a
separate command run against the finished output tree, deliberately kept off
the critical path because it has to decode every picture.

The clusters are written to `report_near_duplicates.csv` *and* back into the
manifest, which is what the gallery's **Near duplicates** view pages over — same
clustering, so the file and the view can never disagree about which set a
picture is in. That view is ordered by set rather than by the sidebar's sort: a
date or name order would scatter every set across the grid, and which pictures
are alike is the whole of what it has to say. Each tile is badged with its set
number and how many are in it.

Tiles here can be ticked, the same way the pending queues can. **Don't keep**
marks the copies in a set you have decided against; the mark is written into the
manifest beside the cluster, so another near-duplicate pass does not lose it,
and it is what a later copy of the same file would be skipped on. Nothing is
deleted — this phase reports and never removes — so the picture stays exactly
where it is, badged, until you act on the report yourself.

Burst shots will show up as clusters. That is expected — read the report and
decide for yourself.

### Which copy survives

1. has a real timestamp (a dated copy always beats an undated twin)
2. highest resolution
3. richest EXIF
4. largest file
5. shortest path

With [Keep original folders](#keeping-the-original-folders) on, two more tests
come before the shortest path, because the surviving copy also decides which
folder the photo is found in: a copy already in the library wins, then one
outside folders named like a backup or a copy ("Backup", "PhotoBackup2019",
"Goa - Copy", "Copy of Goa", "Duplicates").

EXIF richness outranks file size deliberately. Every cluster being ranked is
already pixel-identical, so size is not a proxy for quality — it only reflects
how much metadata or trailing padding a copy carries. Ranking by size first
elected the metadata-stripped or junk-padded re-save over the camera original.

## Filenames and collisions

Original filenames are kept. When two *different* files would land on the same
name in the same folder, the loser gets a stable 6-character content hash
appended: `IMG_0042_a3f9c1.jpg`.

The suffix comes from content, never from a counter. This is what makes reruns
safe — a counter-based scheme silently re-copies the whole library on the second
run as `(1)`, `(2)`, `(3)`.

`unclassified/` folder names work the same way: the first source folder to claim
a name gets it bare, and any *different* source folder with the same basename
gets `name_<hash of its full source path>`. Assignments are recorded in the
manifest and never reshuffle on later runs. `report_unclassified.csv` maps every
folder back to its original full path.

## What lands where

Pictures and videos land side by side in the same month folder.

- Pictures — JPEG, PNG, GIF, BMP, TIFF, WebP, HEIC/HEIF, AVIF, and RAW
  (CR2/NEF/ARW/DNG/ORF/RAF/RW2/...)
- Videos — MP4, MOV, AVI, MKV, WMV, MPG, 3GP, WebM, ...
- **Live Photos** — an iPhone `IMG_1234.HEIC` + `IMG_1234.MOV` pair (video ≤ 4s,
  matching stem, same folder) takes the still's date and source folder, so the
  two halves stay together. Disable with `--no-live-pairs`.
- Sidecars — XMP, AAE, THM, PP3 follow their parent file and are renamed in
  lockstep. A sidecar whose parent was dropped as a duplicate is dropped too.
- Everything else — left in place in the source and listed in
  `report_other.csv`. Nothing is silently discarded.

## Reports

| file | contents |
|---|---|
| `report_summary.txt` | counts by year, dupes collapsed, GiB saved, date-source breakdown, biggest unclassified folders |
| `report_plan.csv` | every source file and where it will go |
| `report_duplicates.csv` | every dropped file, which tier matched, and which copy was kept |
| `report_unclassified.csv` | every undated file, its folder mapping, and why no date was found |
| `report_errors.csv` | unreadable/corrupt/permission-denied files |
| `report_other.csv` | every file *not* copied: junk, unrecognised types, orphan sidecars, and files that vanished from the source |
| `report_audit.csv` | anything the audit could not account for (empty is the goal) |
| `report_near_duplicates.csv` | tier-3 clusters (written by `near-dupes`, and mirrored into the manifest for the gallery's Near duplicates view) |

## The audit

`apply` finishes by checking that every picture and video is in exactly one
accounted-for state: copied and present on disk at the right size, collapsed
into a duplicate whose keeper *was* copied, deliberately ignored, gone from the
source, or logged as an error. Anything else is written to `report_audit.csv`
and makes the exit code non-zero.

It also repairs what it can. A file recorded as copied but missing or truncated
in the output has its copied flag cleared, and `run` makes another pass to put
it back — the source is read-only, so re-copying is always safe.

Two related guarantees fall out of this:

- **A duplicate is never the last copy.** If a keeper fails to copy, a surviving
  member of its cluster is promoted and copied in its place, so collapsing
  duplicates can never mean losing the content.
- **A name already on disk is never reassigned.** Destinations are re-derived on
  every plan; without pinning the ones already written, a changed source could
  hand a copied file's name to different content and overwrite it.

## Re-running after the source changes

Re-running is safe and incremental. Files added to the source are picked up;
files deleted from it are dropped from the plan rather than left behind as
phantom entries that could still be elected keeper over a file that exists.
Files already copied keep the names they have.

Nothing is ever deleted from the output tree — if you remove a photo from the
source after a run, its copy stays in the library.

## Importing from a phone or camera

This replaces the import step of the Windows Photos app. Plug the phone in, press
**Import from device**, and every photo and video on it that the library does
not already have is copied across.

**Choosing the device.** In **Settings → Import from a phone or camera**:

- **Choose phone…** lists the phones and cameras connected over USB. Pick one,
  then the folder your photos are in — usually `DCIM`. Choosing the phone's
  whole storage also brings in WhatsApp media and downloads, along with thousands
  of cached thumbnails and app images from folders like `.thumbnails` and
  `Android/data`.
- **Use a folder…** is for an SD card or a camera that shows up as a drive.

The device is only ever read. Nothing on it is changed or deleted.

**Before the first import**, scan the source if it already holds photos from
this phone. The import recognises what is in the manifest, so files copied into
Source since the last scan are otherwise treated as new. The one exception is
an identical file with the same name in the Import into folder, which is never
copied twice.

**Where files go.** There are two checkboxes, and you can tick either or both:

- **Into Source** copies into the **Import into** folder you set in Settings
  (it must be inside Source; left empty, it is `Source/<device name>/`). Every
  file goes straight into that folder, the way Windows Photos copies, so the
  two can share a folder without doubling up; tick **Keep the device's own
  subfolders** to keep `DCIM/100APPLE/...` instead. Nothing already in Source
  is changed or replaced. If a name is taken by a different file, the new one
  gets the usual `_a3f9c1` content suffix.
- **Into the library** files each photo into `YYYY/MM/`, dated exactly as Dedup
  & consolidate dates it, or [keeps the folders](#keeping-the-original-folders). Live Photo videos go with their stills, and sidecars
  follow their pictures.

With both ticked, the library records the Source copy as the file's source, so
a later Dedup & consolidate sees it as already copied and doesn't copy it again.

**What counts as new.** Files are recognised by content, using the same
fingerprints as the duplicate detection:

- identical bytes,
- or the same image re-saved with different metadata.

So a photo you already have isn't imported again, even renamed or EXIF-stripped,
however it reached the library. A photo can't be fingerprinted while it's still
on the phone, so each one comes across once to be checked.

The manifest keeps a per-device ledger of every file checked. The next import
only transfers files added since then, so a routine top-up reads a few files
rather than the whole camera roll. The plan shows how many files are on the
device, how many were already checked, and how many will be transferred.

**Free space.** Files come across one at a time, and only new ones take up
room, so you don't need space for the whole phone. Room is checked before each
file. If a drive is about to fill up, the import stops there and keeps what it
has done; free some space and import again to carry on. The same goes for
**Cancel** and for a phone that is unplugged or locks itself partway through.

**iPhone.** Set **Settings → Photos → Transfer to Mac or PC** to **Keep
Originals**. On *Automatic* the phone converts photos to JPEG as it sends them.
Converted photos no longer match the copies you already have, so they'd come
in again. The phone also has to be unlocked, and you have to tap **Trust** the
first time.

**Platforms.** Phones are read through Windows Portable Devices, so phone
import works on Windows only (it needs `comtypes`, which `requirements.txt`
installs there). A card or camera that mounts as a drive works everywhere.

**If an imported file goes missing.** A file imported only into the library has
no copy in Source to restore it from. If one is deleted from the library, the
audit reports it, and the next import from the device brings it back.

Errors during an import are listed in `report_errors.csv` with phase `import`.
A file that fails to transfer, for example because the phone was unplugged
mid-file, leaves nothing behind and is tried again on the next import.

## Sifting out memes, screenshots and documents

`clean_library.py` is a separate pass over a finished library. It sorts files
into three outcomes, and the middle one is the point of it:

```
confident photograph  ->  left exactly where it is
confident non-photo   ->  --nonphoto-dir/<verdict>/<original relative path>
anything in between   ->  --review-dir/<best guess>/<original relative path>
```

```
python clean_library.py -i D:\Photos --nonphoto-dir D:\NonPhotos --review-dir D:\Review
python clean_library.py -i D:\Photos --nonphoto-dir D:\NonPhotos --review-dir D:\Review --apply
```

Dry-run is the default. Every decision — including the keeps — lands in
`report_nonphoto.csv` with the probabilities behind it, so a wrong call can be
found afterwards rather than discovered years later.

Both destinations are foldered by verdict (`screenshots/`, `memes/`,
`documents/`, `receipts/`, `charts/`, `artwork/`, `products/`, `maps/`,
`codes/`, `posters/`), so a review folder can be skimmed one class at a time.

### How it avoids false tags

A zero-shot classifier forced to pick a winner will mis-file real photographs.
Five things push against that:

1. **A camera-EXIF fast path.** `Make`, `Model`, `FNumber`, `FocalLength`, GPS
   and friends mean keep, without consulting the model at all. A meme that
   happens to carry EXIF is kept — that is the right way round, because the cost
   of keeping a meme is a meme, and the cost of moving a photograph is a
   photograph the owner has to go find.
2. **Balanced prompts.** Scoring one "a real photograph" prompt against three
   non-photo prompts tilts the softmax against photographs before any image is
   seen. Fourteen photo prompts are scored against the non-photo set and the
   groups are compared by summed probability, with each label's embedding
   averaged over several phrasings.
3. **A floor, not an argmax.** A file moves only when its photograph score is
   below `--move-below` (default 0.10) *and* the winning non-photo class clears
   `--label-above` (0.20). Above `--keep-above` (0.60) it is kept. Everything
   between goes to review. A 0.31-vs-0.30 near-tie is reviewed, not moved.
4. **Unanimity for video.** Frames are sampled by timestamp and *every* one must
   read as non-photo. A home video has dark or blurry frames that a classifier
   will call a screenshot; a majority vote over three frames turns two such
   frames into a moved holiday video.
5. **The file's own name.** A picture whose name starts with "Screenshot" goes to
   review when the model would have kept it. Screenshots of photos and paused
   videos look like photographs, and no model tried could tell them apart.

Raise `--move-below` to move more aggressively, at the cost of more false calls.
Read the report first.

### The model

The default is Google's SigLIP 2 (`google/siglip2-so400m-patch14-384`). On a
sample of 2,847 images from one library, against the small CLIP model used
before:

| | CLIP ViT-B/32 | SigLIP 2 So400m |
|---|---|---|
| Camera photos sent to review or moved | 8.9% | 4.8% |
| Files named "Screenshot" moved out | 71.9% | 76.9% |
| Other pictures sent to review | 16.5% | 11.9% |
| Images scored per second (RX 7800 XT) | 870 | 21 |

It needs about 5 GB of graphics memory at the default `--batch 32`. Without a
capable GPU, use the old model from the command line with
`--model openai/clip-vit-base-patch32`. Changing the model does not re-judge
files that have already been sorted; `--rescan` does.

### The plan is kept, so the model runs once

The dry run and the `--apply` run that follows it used to be two full passes:
the dry run recorded nothing, so the classifier scored every file twice to reach
the same answer. The dry run now writes its decisions down as an *unapplied
plan*, and the confirmed run carries them out rather than re-deriving them —
it does not load torch at all when the plan still stands.

```
plan run    600 files   6.7s
apply run   600 files   0.2s     [plan] 600 of them were already decided …
```

A plan is reused only where it still applies. Each file must have the same size
and mtime as when it was decided, and the *question* must be unchanged — the
thresholds, `--frames`, the model and the prompts are fingerprinted into a plan
key, and a plan written under a different key is ignored. So editing a threshold
between planning and confirming re-checks the files rather than acting on an
answer to a question you have since edited. Anything not covered goes back to
the model, per file:

```
[plan] 9 of them were already decided by the last plan and are reused as-is; 1 still needs the model
```

In the desktop app, clicking **Split non-photos** when an unapplied plan exists
asks first: **Continue** reuses it (and is near-instant), **Start fresh** throws
it away and classifies the library again. On the command line the same choice is
`--rescan`, and reuse is the default.

The verdicts, probabilities and destinations a reused plan produces are
identical to classifying from scratch — the plan stores the decision, not an
approximation of it.

### Applying half a plan

A plan does not have to be finished to be worth carrying out. **Apply**, in the
header of the Pending copy/move view, carries out every decision already on file
and leaves everything still undecided alone — so a split can be cancelled part
way, the files it did decide moved out, and the rest classified later. On the
command line that is `--apply-only`, which carries out the plan and never loads
the model:

```
[plan] 412 of them were already decided by the last plan and are reused as-is
[plan] --apply-only: 588 undecided files are left alone
```

Apply covers both halves: it copies what the consolidate plan decided, then
moves what the split decided. Copies go first, because the copy phase ends with
an audit that restores anything recorded as copied but missing from the library
— and a split that has already run looks exactly like that, since the manifest
never learns the classifier moved those files out.

### Holding files back

The classifier is confident about most things and wrong about a few. Tick the
files in **Manual review** (or in **Non-photos**, or in **Pending copy/move**)
and press **Leave in place**, and they drop out of what an apply would do: the
file stays exactly where it is, and no later run will ask the model about it
again — not after a re-plan, not after an edited threshold, not after **Start
fresh**. It is a decision, not a filter, so it outlives the plan it was made
against.

Held files leave **Pending copy/move** outright — that view answers one
question, "what would Apply do?", and a file you have held back is no longer
part of the answer. They stay listed in the view they were decided in — Manual
review, Non-photos, Deduplicated — badged *left in place*, which is where the
decision can be seen and taken back.

Tick a held file there and press **Undo** to put it back in the plan;
`clean_library.py --clear-exclusions` releases all of them at once. Held files
are listed in `report_nonphoto.csv` and `report_plan.csv` under an `excluded`
column, with no destination — because nothing is going to happen to them.

### Watching it happen

Both progress bars — the one in the dialog and the one on the header chip —
carry a time remaining, next to the count and the percentage.

The rate behind it is measured over a sliding 30-second window rather than
since the job started, because none of this work is uniform: the classifier
tears through the files its EXIF fast path settles and crawls through videos,
and a consolidate pushes a 2 KB thumbnail and a 4 GB movie through the same
counter. An average taken from the start spends the second half of a run still
quoting the first half's rate.

Two things it deliberately will not do. It says nothing for the first couple of
seconds of a phase, or while progress has stalled — an estimate that swings
between "4h" and "20s" is worse than no estimate. And each phase is its own
countdown: a split that carries out an existing plan and then classifies the
rest moves at 8,000 files/s and then at 200, so the first rate is dropped rather
than applied to the second.

`--apply` moves files continuously, a batch at a time, and the classifier's
database is committed on the same boundary — so the gallery can show the split
as it happens rather than only once it is over. While a job is running the
sidebar counts refresh every couple of seconds, and the grid reloads with them
if you are looking at a view the job is changing (**Non-photos**, **Manual
review**, **Pending copy/move** or **Deduplicated**) *and* are at the top of it. Scroll down and it leaves you alone;
losing your place to show you a number is a bad trade.

```
  t(s)   non-photos  review
   5.1           51      13
   5.6          202      54
   6.4          400     112
   7.4          674     190
```

A dry run's decisions do appear here, but never as though they had already
happened. The plan records a destination for every file it intends to move, and
believing that destination would render the plan as fact: thumbnails pointing at
paths nothing has been moved to yet.

So a file the classifier has decided about but not acted on is drawn where it
still is — under the library — with an amber **pending move** badge naming where
it would go: `pending move · memes`, `pending move · review`. Hovering says what
it means, and opening the file repeats it. The badge is the third answer between
"moved" and "nothing is going to happen to this": it appears after a plan run,
and goes away as the confirmed run carries each decision out.

It is listed in the view it is *destined* for — a planned move under
**Non-photos**, a planned review under **Manual review** — rather than in a list
of its own. These two views used to show only what had already been moved, with
a third view holding everything about to be, which meant reading two lists to
answer the one question anyone actually has: what is going to be in Non-photos.
Now one view answers it, and the badge says which rows have not happened yet. A
planned file you delete or move by hand drops out, the same way Manual review
stops listing a file once you have filed it.

**Pending copy/move** is the other half of that: one queue of everything decided
and not yet carried out, across both tools — the files a consolidate will copy
out of the source, and the files a split will move out of the library. Having
just run both plans, it is the whole of what is about to happen. The moves come
first as one block (a single dry run's worth, so they cannot push the copies off
the end of a page), then the copies. It fills when a plan is made and drains as
the plan is applied. It is also where the plan is acted on: tick files to hold
them back, and press **Apply** to carry out the rest.

### Cancelling and resuming

An `--apply` run is resumable, and cancelling one is safe. Press **Cancel** in
the progress dialog, or Ctrl-C on the command line, and the run stops at the
next batch boundary rather than on the spot — it finishes the batch in hand,
commits those decisions and writes the report before exiting. Re-running the
same command picks up where it stopped; `--rescan` starts over.

Stopping at a boundary rather than immediately is the whole point. By the time
the button is pressed the run has already moved files, and the report is written
at the end, so a run killed where it stands leaves files moved with no record
anywhere of where they went. Signal a second time to stop at once anyway.

`report_nonphoto.csv` is rewritten on every run, so for an `--apply` run it is
drawn from the resume database rather than from that run alone: after a cancel
and a resume it still describes the whole library, not just the files the last
run happened to look at.

A cancelled dry run resumes too, now that a plan is recorded: the files it got
through are reused and only the rest go back to the model.

```
[plan] 192 of them were already decided by the last plan and are reused as-is; 408 still need the model
```

What does **not** resume is the other phases. Only `clean_library.py` stops
gracefully; cancelling a consolidate still terminates it, and its own manifest
is what makes that safe.

### Speed

With the default model, most of the time goes on the model itself. With the small
CLIP model it is mostly *decoding*: a 48-megapixel JPEG decoded in full and then
resized to the 224-pixel square CLIP looks at costs more, per file, than the
forward pass does. Four things follow from that:

* **Files are decoded on a pool of threads**, one batch ahead of the model, so
  decoding and the GPU overlap instead of taking turns. `--jobs` sets the thread
  count (default: one per core, capped at 8).
* **JPEGs are decoded at reduced scale** straight out of the DCT, then resized
  once. On a phone-sized photo that is a quarter of the pixels, for free.
* **Images are batched into one forward pass**, `--batch` at a time (default 32;
  raise it on a GPU with memory to spare). Video frames ride in the same batch
  as the stills around them.
* **Half precision on CUDA and MPS.** Measured against fp32 this moves the
  photograph score by 0.0004 on average — far below any threshold that matters.

Together, about **13× faster** on a 600-file library (27 → 355 files/s on an
M-series GPU, measured with the small CLIP model). The reduced-scale decode is the only change that moves verdicts
at all: it shifts the photograph score by ~0.005 on average, which flips only
files already sitting within a rounding error of `--move-below`, and flips them
towards review rather than towards being moved.

Two knobs to reach for if something looks wrong:

* `--jobs 1` decodes serially. Slower, but it attributes a decoder warning to an
  exact file rather than to the batch that was in flight with it.
* `--device cpu` forces fp32 on the CPU, which is still several times quicker
  than the old GPU path was.

`torchvision` is in `requirements-classify.txt` only so that transformers can
use its image processor, which is faster than the PIL fallback. Everything still
runs without it.

## The desktop app in detail

The window is [pywebview](https://pywebview.flowrl.com) over a FastAPI server —
WebView2 on Windows, which ships with Windows 10 and 11, and WebKit on macOS.
The front end is plain HTML, CSS and JavaScript with no build step.

Actions shell out to `photo_consolidate.py` and `clean_library.py` rather than
importing them, so there is one implementation of the logic and the app cannot
drift from the command line. It also means the app never imports torch: the
classifier loads it in its own process, only when you actually classify.

**Security.** The server binds `127.0.0.1` only and every request needs a token
minted at startup, so another process on the machine cannot drive it just by
knowing the port. Serving originals to the lightbox would otherwise be an
arbitrary-file-read hole, so every path is resolved with `realpath` and must land
under one of the four configured directories — which also rejects a symlink
inside the library that points somewhere else.

**Paths are bytes.** A filename that is not valid UTF-8 cannot go through JSON or
`encodeURIComponent`, so the browser holds a base64 reference to the raw bytes
rather than a string that would have been mangled on the way out and back.

**Why it stays fast on a large library.** Two things, both settled by measuring
against a 500k-row manifest rather than by guessing:

- Paging uses a row-value cursor — `(ts, id) > (?, ?)` — against
  `ix_files_grid`, so SQLite seeks straight to the page. A deep page costs about
  0.1ms and does not get slower the further in you scroll; `LIMIT/OFFSET` at the
  same depth costs ~435ms. This is also why views filter one `action` rather than
  `action IN (...)`, and why the Source view is spelled `kind NOT IN (...)`: any
  positive `IN` on the leading index column makes SQLite sort the whole table
  instead, at about 81ms a page.
- Thumbnails are generated only for what scrolls into view. They run at roughly
  28 a second per thread with a scaled decode, so pre-building 500k would be
  about 40 minutes of CPU for images nobody has asked to see.

## The icon

The artwork is drawn by `tools/make_icons.py` rather than stored as a master
image, so a colour change is an edit to that file followed by a re-run. It
writes the page favicon, a multi-size `.ico` and an `.icns` into `assets/`.

```
python3 tools/make_icons.py
```

Getting it onto the thing people actually click differs by platform, because
neither OS takes an icon from a script file:

- **Windows** — the first run of `PhotoLibrary.bat` drops a `Simple Photo Manager.lnk`
  beside it, pointing at the `.bat` and carrying the icon. Pin that, or copy it
  to the desktop. A `.bat` itself always shows the generic script icon and
  nothing can change that. Delete the shortcut if you do not want it; it is only
  created when it is absent.
- **macOS** — `sh tools/make_macos_app.sh` builds `Simple Photo Manager.app`, a thin
  bundle that carries the `.icns` and hands straight back to
  `PhotoLibrary.command`. The project path is baked in at build time, so the
  bundle keeps working from `/Applications`.

The Dock and taskbar icon of the *running* window comes from
`webview.start(icon=...)` in `photo_ui.py`. pywebview's docstring says that
argument is GTK/Qt only; it is not — the WinForms and cocoa backends both read
the same `_state['icon']` while building the window, on the thread that owns
it.

Two things there are load-bearing, both because they fail as a hang rather than
as an error:

- **Do not set the icon from a `shown` handler instead.** pywebview runs those
  on a worker thread, and assigning `Form.Icon` off the UI thread wedges the
  WinForms message pump: the window appears, immediately reads "not
  responding", and nothing is logged.
- **The `.ico` is written with BMP entries**, not Pillow's default
  PNG-compressed ones, which `System.Drawing.Icon` rejects at the small sizes.
  It throws inside the Form constructor, so the symptom is a window that never
  opens.

## Windows notes

- Paths longer than 260 characters are handled via the `\\?\` prefix, and
  generated output paths are capped at 240 characters.
- Illegal characters and reserved device names (`CON`, `PRN`, `LPT1`, ...) are
  sanitized out of folder names.
- Symlinks and junctions are never followed, so a self-referencing backup folder
  can't send the walk into a loop.
- A filename that isn't valid UTF-8 — routine on a FAT32 backup drive — can't be
  stored by Python's SQLite bindings. The scan falls back to inserting one file
  at a time so that only the offending name is skipped and reported, instead of
  the batch of 5000 it was in taking the whole run down.
- Errors log and continue. On a 500k-file library, a run that aborts on the
  first oddity never finishes.

## Rough cost on 500k files / 1TB

- `scan` — minutes (metadata only, no file contents read)
- `plan` — well under an hour; size-bucketing means only a small fraction of the
  1TB is actually read
- `apply` — a few hours, dominated by the cross-drive copy plus verification
- `near-dupes` — hours, separate, run it whenever

Copying to a **different physical drive** than the source is by far the biggest
speedup available; same-drive copies halve throughput by making the heads seek
between read and write.
