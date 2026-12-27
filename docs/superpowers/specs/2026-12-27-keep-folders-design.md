# Keep original folders, and group the gallery by date: design

Date: 2026-12-27 · Status: approved and built

## Why

Some photos have no recoverable date. The tool then falls back to the file's
modified time, which is often just the day it was copied, and files the photo
under the wrong `YYYY/MM/`. The folder a photo was found in is reliable; a
guessed date is not. So the library should be able to keep the original folders,
and browsing by date should come from the gallery's index instead.

## Goals

- An option to consolidate without moving photos into date folders.
- Year/month browsing in this app's gallery, whichever layout the library uses.
- A guessed date is never presented as a real one.

## Non-goals

- Rearranging a library that is already copied. Files keep the names they have.
  To get the original layout throughout, consolidate into a new Output folder.
- Editing or correcting dates.
- Changing how dates are found, or which duplicate is kept when sorting by date.

## Anti-goals

- Weakening existing promises: Source untouched, nothing overwritten, nothing
  written before confirm, a duplicate never the last copy, a clean audit.
- Slowing the gallery down on a 500k-file library.

## Approaches

1. **Choose the layout when destinations are assigned, and group by date in a
   gallery query. Chosen by Claude.** Only the folder part of the
   destination changes; dedup, copying, verification and audit work as they do
   now. The date view uses the dates and indexes already in the manifest.
2. **Keep date folders, but send guessed dates to `unclassified/`.** Smaller,
   but still imposes the hierarchy the option is meant to avoid.
3. **Keep original folders and also build a date tree of links.** Browsable in
   Explorer, but links break when files move, and it recreates the tree on disk.

## Design

### The option

- Settings → Consolidation: **Keep original folders (off: sort into year and
  month folders)**. Off by default. Command line: `--keep-folders`.
- `Source/Trips/Goa/IMG_1.jpg` goes to `Library/Trips/Goa/IMG_1.jpg`. Files at
  the top of Source go to the top of the library. Undated files stay in their
  folder too; `unclassified/` is not used.
- Name clashes, sidecars and Live Photos behave as today.
- Duplicates still collapse to one copy, in that copy's own original folder. If
  it fails to copy, its replacement goes in the replacement's own folder.
- Between equally good duplicates, one already in the library is kept, then one
  outside backup-style folders ("Backup", "Goa - Copy"). Added after approval,
  at the user's request.
- Very deep folders: the folder path is kept, and only the file name is
  shortened, never to nothing.
- Changing the setting affects only files not yet copied, from the next plan.
- The plan dialog and reports say "No usable date" instead of
  "Undated → unclassified" when the option is on.

### Import from a device, into the library

- Library only: `Library/<device name>/<folders on device>/`.
- Into Source as well: the library mirrors the path of the Source copy, so both
  sides match.

### Group by date

- The **Group by folder** checkbox becomes a **Group** choice: none, by folder,
  by date. By date shows years, then months, with counts, in the existing tree.
- Dates from EXIF, video metadata or the filename go in their month. Photos
  dated only by modified time, or not at all, go in one **Date uncertain** group.
- Both halves of a Live Photo sit in the still's group.
- Offered in Source, Deduplicated, Imported, Duplicates and Pending copy/move.
  Non-photos, Manual review and Near duplicates stay folder-only.
- Kind filter, search, sorting and paging work inside each group as they do in
  folders.

## Left to the builder

How pending moves are matched to their dates, query details, and test layout.
Tests cover both layouts, name clashes, long paths, re-runs after switching the
setting, failed-keeper replacement, imports, and date grouping. README is updated.
