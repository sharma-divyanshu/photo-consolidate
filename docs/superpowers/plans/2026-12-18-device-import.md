# Device Import Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An Import action that copies every photo and video on a phone, camera or SD card that the library does not already have, into Source (keeping the device's folder layout), into the library (sorted into `YYYY/MM/`), or into both.

**Architecture:** A new `import` subcommand of `photo_consolidate.py` does the work. The UI shells out to it, the same way it does for every other action. Devices sit behind one small interface: a folder-backed version for SD cards and tests, and a Windows Portable Devices (WPD) version for phones. A per-device ledger table in the manifest records which device files have already been checked. Whether a file is new is decided by the manifest's existing SHA-256 and payload fingerprints.

**Tech Stack:** Python 3.10+, SQLite (manifest), `comtypes` (WPD, Windows only), FastAPI and plain JS (UI), pytest.

**Spec:** `docs/superpowers/specs/2026-12-18-device-import-design.md`. Read it before starting; this plan argues from it.

## Global Constraints

- The device is never written to.
- Nothing goes into Source or the library without `--apply`. The dry run writes only to the manifest.
- Never overwrite a file. Name collisions get the content-hash suffix from `_place`.
- A file only appears under its final name once it is complete: write to `.part`, then `os.replace`.
- Staging folder: `<output>/.import_tmp/`. It must be empty when a run ends, whether the run succeeded or failed.
- Source subfolder: `Source/<sanitize_component(device_name)>/<rel path on device>`.
- Library-only rows use `src = "device:<device_name>/<rel_path>"`.
- `comtypes` is imported lazily and only on Windows. Add it to `requirements.txt` as `comtypes>=1.2; sys_platform == "win32"`.
- All paths go through `lp()`, and every device-derived name component goes through `sanitize_component`.
- Work on a branch `feature/device-import`, never on `main`. Each task ends once the full suite passes (`.venv\Scripts\python.exe -m pytest tests -q`), followed by one commit for that task. Commit messages read `import: <what the task delivered>`. Before Task 1, install pytest into the venv once: `.venv\Scripts\python.exe -m pip install pytest`.

## Review Focus

1. **Phone unplugged or locked mid-file.** Expected: no finished-looking file anywhere, no ledger row for that file, an error logged, the run continues with the next file or stops cleanly, and the next import picks it up. Tested in Task 3.
2. **The same photo arriving from a second device, or from the same phone after a reset** (new persistent IDs). Expected: recognized by fingerprint as `known`, with no duplicate. Tested in Task 3.
3. **Running Dedup & consolidate after an import.** Expected: no second copy in the library, no "changed" reset of the imported row, and no errors from `device:` rows. Tested in Tasks 4 and 5.
4. **Two device files with the same name in different device folders, landing in one `YYYY/MM`.** Expected: both kept, the second with a hash suffix. Tested in Task 4.
5. **Device folder names with characters Windows forbids** (`:`, `?`, trailing dots) **or very long paths.** Expected: names are sanitized and the file imports. Tested in Task 4.

---

### Task 1: Device interface and folder-backed device

**Files:**
- Create: `device_source.py`
- Test: `tests/test_import.py` (new; copy the import and `sys.path` header from `tests/test_dedup.py`)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class DeviceFile: object_id: str; persistent_id: str; rel_path: str; size: int; mtime: float`. `rel_path` is posix-style and relative to the chosen device folder.
  - `class FolderDevice: __init__(self, root: str, name: str)`, with `name` attribute, `walk() -> Iterator[DeviceFile]` and `open(f: DeviceFile) -> BinaryIO`.
  - `open_device(device_id: str, device_path: str, name: str)`. An empty `device_id` returns `FolderDevice(device_path, name)`; otherwise it lazily imports `device_wpd` and returns `WpdDevice(device_id, device_path, name)`.

- [ ] **Step 1: Write failing tests**
  - `test_folder_device_walks_every_file_with_posix_rel_paths`: files `DCIM/100APPLE/IMG_1.JPG` and `DCIM/a.mp4` under root. `walk()` yields exactly those `rel_path`s, sizes match `os.path.getsize`, and `persistent_id == rel_path`.
  - `test_folder_device_does_not_follow_symlinks`: skip on platforms where symlinks can't be made. A symlinked directory is not entered.
  - `test_open_device_with_no_id_is_a_folder`: `isinstance(open_device("", root, "Cam"), FolderDevice)`.
- [ ] **Step 2: Run them.** Expected: FAIL (module missing).
- [ ] **Step 3: Implement `device_source.py`.** For FolderDevice: `object_id` is the absolute path, `persistent_id` is `rel_path`, and the walk uses `os.scandir` without following links.
- [ ] **Step 4: Run them.** Expected: PASS, and the full suite still passes.

### Task 2: Ledger, CLI and dry-run plan

**Files:**
- Modify: `photo_consolidate.py`, in `SCHEMA` (≈1150-1235), `Manifest._migrate` (≈1251), `build_parser` (≈3004) and `main` (≈3042)
- Create: `device_import.py`
- Test: `tests/test_import.py`

**Interfaces:**
- Consumes: `DeviceFile`, `open_device` (Task 1).
- Produces:
  - SCHEMA: `imported(device TEXT NOT NULL, persistent_id TEXT NOT NULL, rel_path TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, sha256 TEXT, outcome TEXT NOT NULL, file_id INTEGER, at TEXT NOT NULL, PRIMARY KEY(device, persistent_id))`.
  - A new `files.imported_run TEXT` column, added in `_migrate`, plus `CREATE INDEX IF NOT EXISTS ix_files_imported ON files(imported_run, ts, id)`.
  - `@dataclass class ImportOptions: device_name: str; to_source: bool; to_library: bool; source_root: str | None; output_root: str; live_pairs: bool = True`
  - `@dataclass class ImportPlan: on_device: int; already_checked: int; to_check: list[DeviceFile]; bytes_to_check: int`
  - `plan_import(mf, device, opts: ImportOptions) -> ImportPlan`. Only media and sidecars count (`pc.classify(name) in ("picture", "video", "sidecar")`). A file counts as already checked when its ledger row has the same `(device, persistent_id, size, mtime)`.
  - `phase_import(mf, args) -> int` (the exit code), called from `main` when `args.command == "import"`.
  - CLI: `import -o OUT [-i SRC] --device-path P --device-name N [--device-id ID] [--to-source] [--to-library] [--apply] [--no-live-pairs] [--progress-json]`.

- [ ] **Step 1: Write failing tests.** Drive them through `pc.main([...])`, using the `_exit_code` helper pattern from `test_dedup.py`.
  - `test_import_dry_run_reports_counts_and_writes_nothing`: a device folder with 3 JPEGs and 1 `.txt`. The dry run exits 0. `report_summary`-style counts are logged (`3 to transfer`). Source and output contain nothing except the manifest.
  - `test_import_requires_a_target`: neither `--to-source` nor `--to-library` → exit code 2.
  - `test_import_to_source_requires_an_existing_source`: `--to-source` with `-i` missing, or with a path that doesn't exist → exit 2, and the message names Source.
  - `test_import_creates_a_library_if_there_is_none`: `--to-library` with a fresh `-o` → exit 0 and the manifest exists.
  - `test_ledger_hit_needs_same_size_and_mtime`: insert a ledger row for `a.jpg`; `plan_import` counts it as already checked. After touching the file's mtime, it is in `to_check`.
  - `test_migrate_adds_imported_run_to_an_old_manifest`: create a manifest, drop to a schema without the column (build it with raw SQL), open `Manifest` → the column exists.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** the schema, migration, parser, the `main` dispatch (`import` needs neither an `-i` check nor an existing manifest) and `plan_import`. Validation mirrors `validate_roots`: Source and output may not nest.
- [ ] **Step 4: Run them.** Expected: PASS, and the full suite still passes.

### Task 3: Transfer and the "already have it?" check

**Files:**
- Modify: `device_import.py`
- Test: `tests/test_import.py`

**Interfaces:**
- Consumes: `ImportPlan`, `ImportOptions`, `pc.payload_hash_file`, `pc.payload_prefilter_key`, `pc.read_image_meta`, `pc._sha_for`.
- Produces:
  - `transfer(device, f: DeviceFile, tmp_dir: str) -> tuple[str, str]` returns `(tmp_path, sha256)`. It streams in `pc.CHUNK` blocks to `tmp_path + ".part"`, fsyncs, then renames. On any exception it deletes the `.part` and re-raises.
  - `find_known(mf, path: str, size: int, sha256: str) -> int | None` returns the id of a present row (`(action='copy' AND copied=1)` or a live Source row, i.e. `action IS NOT 'missing'`) with the same bytes or the same payload.
    - **Bytes:** select rows by `size`, and for any with no `sha256`, compute it with `_sha_for`.
    - **Payload:** compute this file's `payload_prefilter_key`, select rows by `pkey`, and compute any missing `payload` with `payload_hash_file`, persisting it.
    - A `device:` row is compared by its stored hashes only, never by reading its `src`.
  - `run_import(mf, device, opts, plan, run_id: str) -> dict` returns `{"new": n, "known": n, "errors": n}`. This task covers the `known` path only; `new` placement is Task 4, so stub it to "leave in staging" for now. It writes a ledger row per file (`outcome` is `"known"` or `"new"`), commits every 200 files, logs errors via `mf.error(None, "import", rel_path, e)`, and empties `.import_tmp` both at **start** and in `finally`. Emptying it at start matters because the UI's Cancel terminates the process, so `finally` never runs.

- [ ] **Step 1: Write failing tests**
  - `test_known_by_bytes_even_when_the_library_never_hashed_it`: plan and apply a Source containing one file with a unique size, then assert its row's `sha256 IS NULL`. Put the same bytes on the device and import → `known == 1`, with nothing new in Source or the library.
  - `test_known_by_payload_after_exif_strip`: the library holds `make_jpeg()` (copy the builder from `test_dedup.py`); the device holds the same with a different APP0 → `known == 1`.
  - `test_second_import_transfers_nothing`: a FolderDevice subclass counts `open()` calls. Import, then import again → the second run's `open` count is 0.
  - `test_reset_phone_is_still_recognized`: import, then change the device's persistent IDs (a subclass that prefixes them) → the second run transfers every file and every one comes out `known`.
  - `test_leftovers_from_a_killed_run_are_cleared`: put a stray `x.part` in `.import_tmp`, then import → it is gone, and nothing from it was placed.
  - `test_failed_stream_leaves_no_file_and_no_ledger_row`: a FolderDevice subclass whose stream raises `OSError` after 10 bytes for one file. The run finishes and the other files are processed. `.import_tmp` is empty, that file has no ledger row, and `errors` has 1 row with phase `import`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** `transfer`, `find_known` and the `known` path of `run_import`.
- [ ] **Step 4: Run them.** Expected: PASS, and the full suite still passes.

### Task 4: Placing new files into Source and the library

**Files:**
- Modify: `device_import.py`
- Test: `tests/test_import.py`

**Interfaces:**
- Consumes: `pc._place`, `pc.sanitize_component`, `pc.read_image_meta`, `pc.read_video_meta`, `pc.date_from_name`, `pc.sane`, `pc.LIVE_PHOTO_MAX_SECONDS`, `pc.SIDECAR_EXTS`.
- Produces:
  - `place_in_source(tmp_path, f, opts) -> str` returns the absolute path written. The path is `Source/<dev>/<sanitized rel_path>`. An identical file already there → return its path without copying; a different one → hash-suffixed name.
  - `place_in_library(mf, tmp_path, f, opts, sha256, taken, date_hint) -> int` returns the new `files.id`.
    - Destination: `YYYY/MM/<name>`, or `unclassified/<dev>/<sanitized rel dir>/<name>`, using the date order from the spec. The device mtime is the last resort.
    - It inserts a fully filled row: `action='copy'`, `copied=1`, `verified=1`, `meta_done=1`, and `sha256`, `payload`, `pkey`, `partial`, `ts`, `ts_source`, `width`, `height`, `duration`, `kind`, `dest`, `imported_run=run_id`.
    - `src`: when Source was also written, it is the Source copy's path, and `parent`, `name`, `size` and `mtime` come from `os.stat` of that copy, so the next scan sees the row as unchanged. Otherwise it is `device:<dev>/<rel_path>`, with `parent = "device:<dev>/<rel dir>"`.
    - `taken` is built the way `assign_destinations` pins names (`copied=1 AND dest IS NOT NULL`).
  - Live Photo pairs: before placing, group `to_check` by device folder. A video of `duration <= LIVE_PHOTO_MAX_SECONDS` whose stem matches a picture's stem takes the picture's date (`date_hint`). Sidecars take their parent's destination stem, renamed in lockstep.
  - `meta.last_import = run_id` is set at the end of every applied run.

- [ ] **Step 1: Write failing tests**
  - `test_into_source_keeps_the_device_layout`: `DCIM/100APPLE/IMG_1.JPG` → `Source/Phone/DCIM/100APPLE/IMG_1.JPG`, with bytes equal.
  - `test_into_source_never_overwrites`: a different file already at that path → the new one gets an `_xxxxxx` suffix and the old one's bytes are unchanged.
  - `test_into_library_is_dated`: a JPEG with EXIF 2021-05-03 → `out/2021/05/IMG_1.JPG`, and its row has `copied=1` and `imported_run` set.
  - `test_undated_goes_to_unclassified_under_the_device`: no usable date, and device mtime set to 1970 → `unclassified/Phone/DCIM/...`.
  - `test_same_name_two_folders_same_month_both_kept`.
  - `test_illegal_and_long_device_names_are_sanitized`: a folder named `a:b?.` and a 200-character file stem → imports, and the path is ≤ `pc.MAX_DEST_PATH`.
  - `test_live_photo_video_follows_its_still`: `IMG_9.HEIC` (dated 2020-02) plus `IMG_9.MOV` (2 s, dated 2023) → both in `2020/02/`. If HEIC fixtures are awkward, use JPEG + MP4 with the same stems.
  - `test_sidecar_is_renamed_with_its_parent`: a colliding `IMG_1.JPG` plus `IMG_1.AAE` → both get the same suffix.
  - `test_both_targets_then_consolidate_copies_nothing_again`: import into both, then `pc.main(["run","-i",src,"-o",out,"--apply"])` → the library holds exactly one copy, the imported row still has `copied=1`, and there are 0 apply errors.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** both placement functions, the pairing, and wiring them into `run_import`.
- [ ] **Step 4: Run them.** Expected: PASS, and the full suite still passes.

### Task 5: Consolidate, audit and near-dupes tolerate `device:` rows

**Files:**
- Modify: `photo_consolidate.py`: every path that opens `row["src"]` (`_meta_worker`, `compute_hashes`, `compute_payload_hashes`, `match_names`, `_sha_for`, `_copy_rows`, `_promote_failed_keepers`) and `phase_audit` (≈2752-2775)
- Test: `tests/test_import.py`

**Interfaces:**
- Produces: a predicate `is_device_src(src: str) -> bool` in `photo_consolidate.py` (`src.startswith("device:")`).
  - Rows matching it are never opened through `src`. Where a phase needs the bytes, it reads the library copy at `dest` instead.
  - The audit reports a missing or wrong-size `device:` row as `"imported from a device and missing from the library - re-import it"`, and does **not** clear its `copied` flag.

- [ ] **Step 1: Write failing tests**
  - `test_consolidate_after_library_only_import_has_no_errors`: a library-only import, then `run --apply` over an unrelated Source → `errors` has 0 rows and the device row is unchanged (`copied=1`, same `dest`).
  - `test_name_match_and_dedup_never_open_a_device_src`: monkeypatch `builtins.open` to raise on any path starting with `device:`, then run `plan` → no exception and 0 errors.
  - `test_audit_reports_but_does_not_repair_a_missing_device_file`: delete the imported library file and run `audit` → a non-zero exit, the reason above in `report_audit.csv`, and the row's `copied` is still 1.
  - `test_near_dupes_covers_imported_files`: run `near-dupes` after an import → the imported row has `dhash` set.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Grep `photo_consolidate.py` for `["src"]` and `src=` reads, and route each through the predicate.
- [ ] **Step 4: Run them.** Expected: PASS, and the full suite still passes.

### Task 6: Windows Portable Devices backend

**Files:**
- Create: `device_wpd.py`
- Modify: `requirements.txt` (add the `comtypes` line from Global Constraints)
- Test: `tests/test_import.py` (import guard only)

**Interfaces:**
- Consumes: the `DeviceFile` contract (Task 1).
- Produces:
  - `list_devices() -> list[dict]`, each `{"id": str, "name": str}`, using `IPortableDeviceManager`.
  - `list_folders(device_id: str, path: str) -> list[str]`, the child folder names of `path`, where `""` means the device root (storage objects).
  - `class WpdDevice(device_id, device_path, name)` implementing `walk()` and `open()`:
    - `object_id` is the WPD object ID, and `persistent_id` is `WPD_OBJECT_PERSISTENT_UNIQUE_ID`.
    - `size` is `WPD_OBJECT_SIZE`, and `mtime` is `WPD_OBJECT_DATE_MODIFIED` (falling back to `DATE_CREATED`) as a POSIX timestamp.
    - `open()` returns a file-like object over `IPortableDeviceResources.GetStream(WPD_RESOURCE_DEFAULT)`, with `read(n)` and `close()`.
  - A friendly error class `DeviceUnavailable(Exception)`. Its message says to connect the device, unlock it, and, on an iPhone, tap "Trust".

- [ ] **Step 1: Write failing tests**
  - `test_device_wpd_imports_without_comtypes_off_windows`: importing `device_wpd` must not raise on any platform, and calling `list_devices()` off Windows raises `DeviceUnavailable`.
- [ ] **Step 2: Run it.** Expected: FAIL.
- [ ] **Step 3: Implement**, using `comtypes.client.GetModule("portabledeviceapi.dll")` and `("portabledevicetypes.dll")` for the generated interfaces.
- [ ] **Step 4: Run it.** Expected: PASS.
- [ ] **Step 5: Manual check with a real phone (needs Divyanshu)**
  - Plug in and unlock the phone, then run `.venv\Scripts\python.exe -c "import device_wpd; print(device_wpd.list_devices())"` → the phone is listed.
  - Run `photo_consolidate.py import --device-id <id> --device-path "Internal Storage/DCIM" --device-name Phone -o <scratch out> --to-library` (a dry run) → a plausible count.
  - Run it again with `--apply` into a scratch output → the files open, and a second dry run says everything is already checked.

### Task 7: UI: settings, picker, Import dialog, Imported view

**Files:**
- Modify: `ui/config.py` (`DEFAULTS`: `device_id: ""`, `device_name: ""`, `device_path: ""`, `import_to_source: True`, `import_to_library: True`)
- Modify: `ui/jobs.py` (`build_command` gains `"import"`, and `WRITES` gains `"import"`)
- Modify: `ui/server.py` (`GET /api/devices` → `list_devices()`; `GET /api/devices/folders?id=&path=` → `list_folders`; both token-guarded, and both return `{"error": msg}` on `DeviceUnavailable`)
- Modify: `ui/library.py` (`VIEWS["imported"] = ("Imported", "imported_run=(SELECT value FROM meta WHERE key='last_import')", False)`, placed after `"library"` in the first `VIEW_GROUPS` section, and added to `DEST_VIEWS`)
- Modify: `ui/static/index.html`, `app.js`, `style.css` (a Device row in Settings with a picker modal, an Import button, and an Import plan dialog matching the sketch in the spec, including the iPhone "Keep Originals" hint)
- Test: `tests/test_ui.py`

**Interfaces:**
- Consumes: the CLI from Task 2, and `list_devices` / `list_folders` / `DeviceUnavailable` from Task 6.
- Produces: `build_command("import", cfg, apply)` → `[py, CONSOLIDATE, "import", "-o", out, "--device-path", p, "--device-name", n, "--progress-json"]`, plus `"-i", src` and `"--device-id", id` when they are set, `"--to-source"` / `"--to-library"` per the config, `"--no-live-pairs"` when `live_pairs` is false, and `"--apply"` when `apply` is true. The dialog's checkboxes POST `/api/config` before starting the job.

- [ ] **Step 1: Write failing tests**
  - `test_import_command_line`: assert the exact argv for these config combinations: both ticked with a device ID; library-only with no Source; apply.
  - `test_import_is_a_write_action`: `"import" in jobs.WRITES`.
  - `test_imported_view_shows_only_the_last_import`: two runs with different `imported_run` values and `meta.last_import` set to the second → the view's page and count return only the second run's rows.
  - The existing `test_no_view_uses_a_positive_IN_on_an_indexed_leading_column` and `test_gallery_queries_do_not_sort` must still pass with the new view. If `gallery_queries_do_not_sort` fails, check `EXPLAIN QUERY PLAN` uses `ix_files_imported`.
  - `test_config_keeps_device_settings`: save, then load, round-trips all five new keys.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** the backend changes, then the front end. Disable the Import button with "Connect <device name> and unlock it" when `/api/devices` doesn't list `device_id`. Disable Confirm when neither box is ticked.
- [ ] **Step 4: Run them.** Expected: PASS, and the full suite still passes.
- [ ] **Step 5: Check in the app.** Launch `PhotoLibrary.bat` and confirm:
  - Settings → Device → Browse lists the phone and its folders.
  - Import → the plan dialog shows the counts.
  - Confirm → progress and cancel work.
  - The Imported view shows the new files.
  - Running Dedup & consolidate afterwards plans 0 new copies for them.

### Task 8: README

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Update the README**
  - Quick start: add an Import step.
  - "What it never does": reword to "never writes to Source, except to add new files under `Source/<device>/` when you import into Source".
  - The folder table: add an Import row.
  - Command line: add the `import` examples.
  - Add an "Importing from a phone or camera" section covering the ledger, the two targets, the Windows-only phone access, and the iPhone "Keep Originals" setting.
  - Reports: errors from imports appear in `report_errors.csv` with phase `import`.
- [ ] **Step 2: Run the full suite.** `.venv\Scripts\python.exe -m pytest tests -q` → all pass.
