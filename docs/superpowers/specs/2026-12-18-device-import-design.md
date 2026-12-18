# Import from a phone or camera — design

Date: 2026-12-18 · Status: draft, awaiting approval

## Why

Microsoft is retiring the Windows Photos app, which was how photos got off the
phone and onto the PC. This replaces that step inside Simple Photo Manager: plug
the phone in, press **Import**, and everything on it that the library does not
already have is copied across. It is a routine, repeated task — every few weeks —
so the second and later imports must be fast and must never bring in duplicates.

## Goals

- Pick a connected phone or camera once, in **Settings**, as its own entry
  beside Source and Output.
- **Import** copies every photo and video on it that is not already known, to
  either or both of:
  - **Into Source** — keeps the device's own folder layout, under
    `Source/<device name>/<path on device>`.
  - **Into the library** — dated `YYYY/MM/` placement, exactly as Dedup &
    consolidate files things.
- "Already known" uses the library's existing fingerprints, so a photo that was
  imported before, or reached the library some other way (a backup, a renamed
  copy, a re-save with stripped EXIF), is skipped.
- Re-imports only read files added to the device since the last import.

## Non-goals

- Deleting or changing anything on the device. The device is read-only, like
  Source is today. (Photos offered "delete after import"; this does not.)
- Phone access on macOS/Linux. Phones are read on Windows only. A camera SD card
  in a card reader is an ordinary folder and works on every platform.
- Tier-3 (same-name lookalike) and near-duplicate matching at import time. Those
  stay with Dedup & consolidate and Near duplicates, as today.

## Anti-goals (failure even if it "works")

- Losing a photo: a file skipped as "already have it" that the library does not
  actually have, or a partly-transferred file left looking finished.
- Breaking the app's existing promises: nothing written before a confirm click,
  nothing overwritten, a duplicate never the last copy, the audit stays clean.
- Re-reading the whole camera roll on every import.

## Approaches considered

1. **Direct device access — chosen.** Read the phone through Windows' Portable
   Devices API (WPD) using `comtypes` (pure Python, new dependency in
   `requirements.txt`, Windows-only import). Streams each file, so progress,
   cancel and per-file errors work like every other job, and file name, size
   and date come without a transfer.
2. **Explorer shell copy** (`pywin32`, `Shell.Application` CopyHere). Less code,
   but the copy is asynchronous with no reliable completion signal and can raise
   its own dialogs; progress, cancel and error reporting would be guesswork.
   Rejected for a tool whose point is never losing a photo.
3. **Mount the phone as a drive letter.** Needs third-party drivers. Rejected.

## How it works

### Settings

A new **Device** entry. **Browse** opens a picker that lists connected portable
devices and lets you descend into a folder (normally `Internal storage/DCIM`;
on an iPhone, `Internal Storage/DCIM`). It can also be an ordinary folder path,
for an SD card. Stored in `config.json` as:

- `device_id` — the WPD device ID (empty for a folder path)
- `device_name` — friendly name, used for display and as the Source subfolder
  name (sanitized with `sanitize_component`)
- `device_path` — the folder on the device, or the filesystem path
- `import_to_source`, `import_to_library` — the two checkboxes, both default on

The device setting is never written to. When the device is not connected, the
Import button is disabled with "Connect <device name> and unlock it". An iPhone
needs to be unlocked and to have trusted the PC; the error should say so.

### The command

A new subcommand, like every other action, so the UI shells out to it and the
command line can do the same:

```
python photo_consolidate.py import --device <id> --device-path DCIM -o D:\Photos [-i E:\PhotoBackup] [--to-source] [--to-library] [--apply]
python photo_consolidate.py import --device-path F:\DCIM ...            # SD card / folder
```

The WPD code lives in its own module (`device_wpd.py`) behind a small interface
— `list_devices()`, `list_folder()`, `walk(root)` yielding
`(object_id, persistent_id, rel_path, name, size, mtime)`, and
`open_stream(object_id)` — with a folder-backed implementation of the same
interface for SD cards. Tests use the folder-backed one, so nothing in the
test suite needs a phone.

### Plan, then confirm (same two steps as today)

**Plan (dry run, default).** Walks the device folder without transferring
anything, and checks every media file against a per-device ledger (below). It
reports: files on the device, files already checked on an earlier import,
files that will be transferred and checked now (count and GiB), and the free
space at each destination. Nothing is written except the manifest's ledger
bookkeeping.

**Confirm (`--apply`).** For each unchecked file:

1. Stream it into `Output/.import_tmp/` (same drive as the library, so the later
   move is a rename), computing SHA-256 on the way. Write to `.part`, rename
   when whole — the `copy_and_hash` pattern.
2. Compute the tier-2 payload hash (`payload_hash_file`).
3. **Known?** If the SHA-256 or payload hash matches any row in `files` whose
   content is actually present (copied keeper, or a live Source file), it is a
   duplicate: record it in the ledger as `known`, delete the temp copy.
   Careful: the scan's size pruning means many rows have **no** `sha256` (any
   file whose size was unique was never hashed). So match by size first
   (`ix_files_size`), and hash same-size candidates on demand with `_sha_for`.
   Do the same for payload: match `pkey` (dimensions + payload length) first,
   then compute the candidate's `payload` if it is missing. A lookup on
   `sha256` alone would let real duplicates through.
4. **New?** Place it:
   - *Into Source:* copy to `Source/<device name>/<rel path>`. Never overwrite:
     an existing different file at that path gets the content-hash suffix rule
     from `_place`. An existing identical file counts as already placed.
   - *Into the library:* read its date with the existing metadata code
     (`read_image_meta` / `read_video_meta` / `date_from_name` / mtime from the
     device), choose `YYYY/MM/` or `unclassified/<device name>/<rel dir>` the way
     `assign_destinations` does, name it with `_place`, move it in, and insert a
     `files` row with `action='copy'`, `copied=1`, `verified=1` and all hashes
     filled.
   - Both: do both. The `files` row's `src` is the **Source copy's path**, so the
     next Dedup & consolidate scan finds the row it already has under Source and
     does not copy it a second time.
   - Library only: `src` is a virtual `device:<device_name>/<rel path>`.
5. Record the outcome in the ledger, commit in batches (like the split does) so
   a cancel loses nothing already done, and delete the temp file.

Errors are logged to `errors` / `report_errors.csv` and the run carries on.
Cancel stops at the next file boundary.

### The per-device ledger

New table in the manifest:

```
imported(device TEXT, persistent_id TEXT, rel_path TEXT, size INTEGER,
         mtime REAL, sha256 TEXT, outcome TEXT, file_id INTEGER, at TEXT,
         PRIMARY KEY(device, persistent_id))
```

`outcome` is `new` (placed) or `known` (duplicate). A device file whose
persistent ID, size and mtime match a ledger row is skipped without transfer.
That is what makes the second import fast. A changed size or mtime makes the file
count as unchecked again. When the device gives no persistent ID, use
`rel_path`.

### Live Photos and sidecars

An iPhone exposes `IMG_1234.HEIC`, `IMG_1234.MOV` and sometimes `.AAE` in the same
folder. For library placement, a short `.MOV` whose stem matches a picture in
the same device folder takes that picture's date and destination folder, using the
same ≤4s rule as `pair_live_photos`. Sidecars follow their parent and are renamed
in lockstep. Into Source, the device layout is kept as-is, so this needs no
special handling.

### Audit and the gallery

- The audit must accept `device:` rows. They are copied and verified. If one goes
  missing from the library later, it cannot be repaired from a source, so it is
  reported in `report_audit.csv` with "re-import from <device>" instead of having
  its copied flag cleared. For rows whose `src` is a Source copy, nothing changes.
- The sidebar gets an **Imported** view under *Deduplicate & copy*, paging over
  `files` rows that came from the most recent import (newest first). It answers
  the question people ask after an import: "what did it bring in?"

### UI

A new **Import** action beside Dedup & consolidate. The plan dialog shows:

```
Import from  Divya's iPhone · Internal Storage/DCIM
  4,812 files on the device
  4,630 already checked on an earlier import
    182 to transfer and check  (1.9 GiB)

  [x] Into Source     E:\PhotoBackup\Divya's iPhone\...   (412 GiB free)
  [x] Into library    D:\Photos\YYYY\MM\...               (88 GiB free)

                                       [Cancel]  [Import 182 files]
```

The checkboxes start from the saved settings, and changing them here also saves
them. Confirm is disabled if neither is ticked. Progress, time remaining, cancel
and reattach-on-reopen all come from the existing job machinery (`ui/jobs.py`),
with `import` added to `build_command` and to `WRITES`.

## Constraints

- **Writing into Source is new.** Until now the app has promised never to write to
  Source. "Into Source" is an explicit opt-in. It adds files and never changes
  or removes one, and the README's promise is reworded to match.
- **iPhone transfer format.** With the iPhone's *Settings → Photos → Transfer to
  Mac or PC* set to *Automatic*, the phone converts HEIC to JPEG while sending.
  This produces different bytes, so the fingerprints won't match files already
  in the library from earlier imports. The plan dialog should tell iPhone users
  to set it to *Keep Originals*, and the README should say so too.
- Windows long paths, illegal characters and reserved names go through the
  existing `lp()` / `sanitize_component` helpers. Device folder names are
  user-controlled, so they must be sanitized too.
- `comtypes` is imported lazily and only on Windows, so the app still starts
  without it (consistent with every other optional dependency).

## Decided by Divyanshu

- The device is a separate entry in Settings.
- The same fingerprinting decides what is new.
- Two checkboxes: Into Source (keep folder layout) and Into library (sorted by
  date). Either or both.
- Read phones through direct device access (WPD), not Explorer copy.

## Builder's calls (marked as mine, open to change)

- Plan/confirm in two steps, like the existing actions.
- Staging in `Output/.import_tmp/` on the library's drive.
- Ledger table in the manifest, keyed by device and persistent ID.
- Source subfolder is `Source/<device name>/`.
- Library-only imports use virtual `device:` sources, and the audit reports
  rather than repairs them.
- An **Imported** gallery view.
- Phones are read on Windows only. Folder paths work everywhere.
- "Into Source" ticked but Source unset or unplugged: the plan refuses with that
  reason rather than silently importing to the library only. "Into library"
  with no library yet: the import creates the manifest, as `scan` does.
- Source subfolder name is fixed when the device is chosen in Settings, so
  renaming the phone later does not start a second folder.

## Left to the builder

- WPD property and interface details (`comtypes` generated wrappers or
  hand-declared interfaces), and how the device picker browses folders.
- Batch size for commits, and the exact wording of the dialog.
- Whether the folder-backed device implementation reuses `walk_tree`.
