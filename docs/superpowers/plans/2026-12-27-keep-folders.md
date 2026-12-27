# Keep Original Folders Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An option to keep Source's own folders in the library, and year/month grouping in the gallery.

**Architecture:** Only the folder part of a destination changes, in `assign_destinations` and the two other places that choose one (keeper promotion, device import). The gallery's existing folder tree gains a second grouping key, computed from `ts` and `ts_source`.

**Tech Stack:** Python, SQLite, FastAPI, plain JS, pytest.

**Spec:** `docs/superpowers/specs/2026-12-27-keep-folders-design.md`

## Global Constraints

- Off by default; with it off, destinations are byte-for-byte what they are today.
- Files already copied keep their names. Source is never written to.
- A date is uncertain when `ts IS NULL` or `ts_source = 'fs_mtime'`. Label: `Date uncertain`.
- Flag `--keep-folders`; setting `keep_folders`; manifest meta `layout` = `folders` | `dates`.
- Work on branch `keep-folders`, one commit per task.

## Review Focus

- Files at the top of Source: destination has no leading slash (Task 1).
- Folder path near or over 240 characters: file name keeps at least 16 characters and the file copies (Task 1).
- `plan --keep-folders`, then `apply` without the flag: promotion still keeps folders (Task 1).
- Live Photo whose still has only a guessed date: both halves in Date uncertain (Tasks 2, 3).
- Paging a month or Date uncertain one row at a time: every row once (Task 3).

### Task 1: Placement

**Files:** `photo_consolidate.py`, `tests/test_layout.py` (new)

**Produces:** `keep_rel_dir(src_dir: str, input_root: str) -> str | None` (posix, sanitized, `""` for the root, `None` when outside it); `args.keep_folders: bool`; `layout` in the done event.

- [ ] Tests: nested/root/undated destinations; default unchanged; same-named different files in one folder; duplicates keep one copy in its own folder; sidecar and Live Photo beside the picture; long folder path; switching the option leaves copied files alone; promotion uses the replacement's own folder. Run, see them fail.
- [ ] Implement. `_place` must accept `rel_dir == ""`. Promotion reads `layout` from the manifest.
- [ ] Reports: with `folders`, the summary says `no usable date`, not `undated -> unclassified`.
- [ ] `python -m pytest -q` passes; commit.

### Task 2: Device import

**Files:** `device_import.py`, `tests/test_layout.py`

**Consumes:** `keep_rel_dir`. **Produces:** `ImportOptions.keep_folders: bool = False`.

- [ ] Tests: library only gives `<device>/<device folders>/name`; with Into Source the library path equals the Source-relative path; a Live Photo video whose still's date is `fs_mtime` is recorded as `fs_mtime`. Fail, implement, pass, commit.

### Task 3: Date grouping, server side

**Files:** `ui/library.py`, `ui/server.py`, `tests/test_layout.py`

**Produces:** `group: str = "folder"` on `Library.folders`, `Library.page`, `/api/folders`, `/api/files`. With `date`, `dir`/`folder` is `YYYY/MM` or `Date uncertain`. Views without dates (`nonphotos`, `review`, `neardupes`) ignore it.

- [ ] Tests: groups and counts; paging; Live Photo halves together; kind and search filters; pending moves under their photo's month; unsupported views unaffected. Fail, implement, pass.
- [ ] Time a month page and the tree on a 500k-row manifest; commit.

### Task 4: App and docs

**Files:** `ui/config.py`, `ui/jobs.py`, `ui/static/index.html`, `ui/static/app.js`, `README.md`, `tests/test_layout.py`

- [ ] Test: `build_command` passes `--keep-folders` for consolidate and import only when set.
- [ ] Checkbox `Keep original folders (off: sort into year and month folders)`; `Group` select (none / by folder / by date) replacing `#treemode`; plan dialog says `No usable date`.
- [ ] README; full test run; drive the real app with a sample library; commit.
