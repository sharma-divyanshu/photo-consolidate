"""The gallery's read model, over the manifest and the classifier's state.

Both databases are opened read-only: the UI displays what the CLIs decided and
must never be able to alter a manifest.  Both are in WAL mode, so these queries
run happily while a job is writing.

The single exception is `excluded`, the column that records a file the user has
held back by hand.  That is a decision the UI owns rather than displays, so
`set_excluded` opens one short-lived writable connection for it -- and may
touch nothing else.
"""
from __future__ import annotations

import base64
import contextlib
import os
import sqlite3
import threading
import time


def ref_for(path: str) -> str:
    """A URL-safe handle for a filesystem path.

    Paths are bytes, not text.  A name that is not valid UTF-8 comes back from
    SQLite carrying surrogates, and those can neither be JSON-encoded nor put
    through encodeURIComponent -- so the path is carried as base64 of its raw
    bytes and never has to survive a text round trip.
    """
    return base64.urlsafe_b64encode(
        path.encode("utf-8", "surrogateescape")).decode("ascii")


def path_from_ref(ref: str) -> str:
    pad = "=" * (-len(ref) % 4)
    return base64.urlsafe_b64decode(ref + pad).decode("utf-8", "surrogateescape")


def _exists(path: str) -> bool:
    r"""os.path.exists, but able to see past Windows' 260-character limit.

    Without the \?\ prefix a long destination reports as missing and the
    gallery draws it as a broken file -- and this tool generates deep paths by
    design.
    """
    return bool(path) and os.path.exists(lp(path))


def display(text):
    """A string safe to put in JSON: lone surrogates become U+FFFD."""
    if not isinstance(text, str):
        return text
    return text.encode("utf-8", "replace").decode("utf-8", "replace")


from photo_consolidate import lp

MANIFEST_NAME = ".photo_consolidate.sqlite"
CLASSIFY_NAME = ".photo_classify.sqlite"

# Media that still exists in the source, mirroring photo_consolidate.LIVE_MEDIA.
LIVE_MEDIA = "kind IN ('picture','video') AND action IS NOT 'missing'"

# view -> (label, WHERE clause over `files`, needs the classifier DB)
#
# Two shapes here are deliberate, and both were chosen by measurement against a
# 500k-row manifest.  `kind NOT IN (...)` rather than `kind IN ('picture',
# 'video')`: the positive form makes SQLite sort all 500k rows (~81ms a page),
# the negative form lets it read the date index in order (~0.1ms).  And Library
# is `action='copy'` alone rather than `action IN ('copy','sidecar')`, because
# any IN over the leading index column forces the same sort -- sidecars are
# metadata files with nothing to show in a picture grid anyway.
VIEWS = {
    # A file imported only into the library has no file in Source.
    "source":       ("Source",        "kind NOT IN ('other','sidecar') "
                                      "AND action IS NOT 'missing' "
                                      "AND src NOT LIKE 'device:%'", False),
    "library":      ("Deduplicated",  "action='copy' AND copied=1", False),
    # What the most recent import brought in.  Seeks ix_files_imported.
    "imported":     ("Imported",      "imported_run=(SELECT value FROM meta "
                                      "WHERE key='last_import')", False),
    "nonphotos":    ("Non-photos",    "", True),
    "neardupes":    ("Near duplicates", "", False),
    "duplicates":   ("Duplicates",    "action='dup'", False),
    "other":        ("Other",         "action IN ('ignore','orphan','missing')", False),
    "pending":      ("Pending copy/move", "action='copy' AND copied=0", False),
    "review":       ("Manual review", "", True),
}

# The sidebar in two sections, one per half of the tool.  The split is by which
# pass produced the view: the first group is everything the dedup-and-copy pass
# knows about -- what was found, what was kept, what was collapsed, and what it
# has still to copy -- and the second is what the classifier decided, including
# the pile it wants a person to settle.
VIEW_GROUPS = (
    ("Deduplicate & copy", ("source", "library", "imported", "duplicates",
                            "neardupes",
                            "pending", "other")),
    ("Split non-photos & move", ("nonphotos", "review")),
)

# Views drawn from the classifier's table rather than the manifest.
CLASSIFY_VIEWS = ("nonphotos", "review")

# Near duplicates is neither: it is the manifest, but the `nd` fingerprint
# table rather than `files`, and it has no `action` to filter on.
ND_VIEW = "neardupes"

# which database and table each hold-back flag lives in.  `nd` shares the
# manifest file with `files` but is its own table, because a near-duplicate is
# known by its library path and has no row in `files` under that name.
_HELD_IN = {"manifest": ("manifest", "files"),
            "classify": ("classify", "seen"),
            "nd": ("manifest", "nd")}

# sort key -> the column the cursor carries.  Plain columns only: an expression
# such as IFNULL(ts,'') cannot be used as an index seek key, which is what made
# deep pages cost hundreds of milliseconds before.
SORTS = {"date": "ts", "name": "name", "size": "size", "path": "src"}

COUNT_TTL = 5.0         # seconds; a full count over 450k rows costs ~440ms

# The folder tree groups each row by the directory of the path the gallery
# actually shows, which is a different column depending on the view: a Library
# row lives at `dest` under the output root, a Source or Duplicates row only
# ever lives at `src`, whose directory is already denormalised into `parent`.
#
# Both are indexed (ix_files_dest, ix_files_parent), which is the whole reason
# for splitting them rather than grouping on one COALESCE expression: expanding
# a folder has to be an index seek.  A folder of dest rows is a range scan
# ("dir/" <= dest < "dir0", `0` being the byte after `/`) narrowed to direct
# children; a folder of src rows is a plain equality on `parent`.
DEST_VIEWS = {"library", "pending", "imported"}

FOLDER_TTL = 30.0       # seconds; the GROUP BY is a scan, unlike the counts
FOLDER_LIMIT = 5000     # rows the tree can draw before it stops being a tree


def folder_col(view: str) -> str:
    return "dest" if view in DEST_VIEWS else "parent"


def _dir_expr(col: str) -> str:
    """SQL for the directory part of `col`, normalised to forward slashes.

    rtrim(X, Y) strips any character *in Y* off the right of X.  Passing every
    non-slash character of X as Y therefore eats the basename and stops dead at
    the last separator, giving the parent prefix -- which a second rtrim strips
    the trailing slash from.  It is the only way to do this in stock SQLite
    without a UDF, and a UDF is not an option on a read-only connection shared
    with the CLIs.
    """
    p = f"replace({col}, '\\', '/')"
    return f"rtrim(rtrim({p}, replace({p}, '/', '')), '/')"


# Grouping by date instead of by folder.  Only a month the photo itself gives
# counts: a file whose date is merely when it was last written goes in one
# group of its own, with those that have no date at all, rather than being
# shown under a month that is probably just the day it was copied.
UNCERTAIN = "Date uncertain"
_IS_UNCERTAIN = "(ts IS NULL OR ts_source IS 'fs_mtime')"
_OWN_GROUP = (f"CASE WHEN {_IS_UNCERTAIN} THEN '{UNCERTAIN}' "
              "ELSE substr(ts,1,4) || '/' || substr(ts,6,2) END")
# The moving half of a Live Photo goes wherever its still goes.
_PAIRED_VIDEO = "(kind='video' AND pair_of IS NOT NULL)"
DATE_GROUP = (f"CASE WHEN {_PAIRED_VIDEO} THEN IFNULL((SELECT "
              + _OWN_GROUP.replace("ts", "s.ts")
              + f" FROM files s WHERE s.id=files.pair_of), '{UNCERTAIN}') "
              f"ELSE {_OWN_GROUP} END")


def date_grouped(view: str, group: str) -> bool:
    """Whether to group by date: asked for, and the view's rows have dates."""
    return (group == "date" and view != ND_VIEW
            and view not in CLASSIFY_VIEWS)


def _date_clause(group: str):
    """Restrict a page to one date group, as DATE_GROUP defines them.

    A month is a set of ids found by a range over `ts`, which SQLite can seek
    to.  The unary + keeps it off the `kind` index, which it would otherwise
    prefer and which matches most of the library.
    """
    if group == UNCERTAIN:
        own, params = _IS_UNCERTAIN, []
    else:
        month = group.replace("/", "-")
        # '.' is the byte after '-', so this is exactly "<month>-...".
        own = "(ts >= ? AND ts < ? AND ts_source IS NOT 'fs_mtime')"
        params = [month + "-", month + "."]
    videos = (f"SELECT pair_of FROM files WHERE +kind='picture' "
              f"AND pair_of IS NOT NULL AND {own}")
    if group == UNCERTAIN:
        return (f"(({own} AND NOT {_PAIRED_VIDEO}) "
                f"OR ({_PAIRED_VIDEO} AND id IN ({videos})))", params + params)
    return (f"id IN (SELECT id FROM files WHERE {own} AND NOT {_PAIRED_VIDEO} "
            f"UNION ALL {videos})", params + params)


def dirname(path: str) -> str:
    """The Python twin of _dir_expr, so both sides agree on every edge case."""
    p = path.replace("\\", "/")
    i = p.rfind("/")
    return p[:i].rstrip("/") if i >= 0 else ""


def _parse_cursor(cursor, default_phase="null"):
    """Split a cursor into (phase, sort key, last id).

    One shape for every phase -- "phase|key|id", either of the last two empty --
    so that handing back "null||" to start a phase from its beginning parses the
    same way as a mid-phase cursor.  A malformed cursor restarts the view rather
    than raising; it comes from a URL and can be anything.
    """
    if not cursor:
        return default_phase, None, None
    parts = cursor.split("|")
    phase = parts[0] if parts[0] in ("null", "dated") else default_phase
    key = parts[1] if len(parts) > 1 and parts[1] != "" else None
    last_id = None
    if len(parts) > 2 and parts[2] != "":
        try:
            last_id = int(parts[2])
        except ValueError:
            pass
    return phase, key, last_id


def _ro(path: str):
    """Read-only connection, or None when the database is not there yet."""
    if not path or not os.path.exists(path):
        return None
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        # A photo library collected over years contains filenames that are not
        # valid UTF-8 -- Latin-1 names, mojibake off a FAT32 backup.  The default
        # text factory raises on those, which would take out a whole page of the
        # gallery because of one oddly-named file.  surrogateescape is what the
        # rest of the tool already uses for exactly this.
        db.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
        return db
    except sqlite3.Error:
        return None


@contextlib.contextmanager
def _rw(path: str):
    """A short-lived writable connection, for the one column the UI owns.

    Every other handle in this module is `mode=ro`, and that stays true: this
    one is opened for a single batch of UPDATEs and closed again, never cached
    on the thread-local like the read connections are.  The busy timeout is what
    keeps a click during a running job from failing instantly -- though the
    server refuses those outright, because the point is not to race the CLI.
    """
    if not path or not os.path.exists(path):
        yield None
        return
    db = sqlite3.connect(path, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        db.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
        db.execute("PRAGMA busy_timeout=5000")
        yield db
    finally:
        try:
            db.close()
        except sqlite3.Error:
            pass


class Library:
    """Opens both databases lazily and re-opens them when they appear.

    A fresh install has neither file until the first scan runs, and the UI has
    to stay usable in that state rather than refusing to start.
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.output = cfg.get("output_dir") or ""
        # One connection per thread.  A sqlite3 connection is not safe for
        # concurrent use, and the server answers requests on a thread pool -- the
        # browser alone fires a view query, a page query and a dozen thumbnail
        # requests at once.  Sharing one connection produced sporadic garbage
        # reads (a UnicodeDecodeError mid-page) rather than a clean failure,
        # which is the worst way for this to go wrong.
        self._local = threading.local()
        self._counts = None
        self._counts_at = 0.0
        self._folders = {}      # (view, kind, q) -> (built_at, result)
        self._lock = threading.Lock()

    # -- connections -------------------------------------------------------
    def _conn(self, which: str):
        cache = getattr(self._local, "conns", None)
        if cache is None:
            cache = self._local.conns = {}
        if cache.get(which) is None:
            # Deliberately not caching the miss.  These databases are written by
            # a job that runs while the window is open, so "not there yet" is a
            # statement about ten seconds ago -- caching it meant the Non-photos
            # view stayed empty after the very first split until the app was
            # restarted.  A miss costs one stat, which is what _ro does first.
            if which == "manifest":
                cache[which] = _ro(os.path.join(self.output, MANIFEST_NAME))
            else:
                for base in (self.cfg.get("nonphoto_dir"),
                             self.cfg.get("review_dir"), self.output):
                    if base:
                        db = _ro(os.path.join(base, CLASSIFY_NAME))
                        if db is not None:
                            cache[which] = db
                            break
        return cache.get(which)

    @property
    def manifest(self):
        return self._conn("manifest")

    @property
    def classify(self):
        return self._conn("classify")

    @property
    def applied_only(self) -> str:
        """SQL restricting the classifier's table to decisions it acted on.

        A dry run records what it *would* do, destination included, so without
        this the gallery would show a plan as though it had already happened:
        files listed under Non-photos that are still in the library, and Library
        thumbnails pointing at paths nothing has been moved to yet.

        Older databases have no such column, and everything in them was applied.
        """
        db = self.classify
        if db is None:
            return ""
        flag = getattr(self._local, "applied_sql", None)
        if flag is None:
            try:
                cols = {r[1] for r in db.execute("PRAGMA table_info(seen)")}
                flag = " AND applied=1" if "applied" in cols else ""
            except sqlite3.Error:
                flag = ""
            self._local.applied_sql = flag
        return flag

    def close(self):
        cache = getattr(self._local, "conns", None) or {}
        for db in cache.values():
            if db is not None:
                try:
                    db.close()
                except sqlite3.Error:
                    pass
        self._local.conns = {}
        # Both are statements about the schema of the handles just dropped: a
        # job can migrate a database while the window is open, and a probe
        # cached against the old one would go on hiding a column that now exists.
        self._local.applied_sql = None
        self._local.has_excluded = None

    # -- the cross-database join -------------------------------------------
    def _classify_maps(self) -> tuple[dict, dict]:
        """(moved, planned) in one pass over the classifier's table.

        Both are full scans -- `moved_to` has no index and could not use one --
        so asking for them separately would read the whole table twice on every
        page.  A library's worth of decisions is a row per file, which is the
        one place in the gallery where that difference is worth the joint
        method.
        """
        db = self.classify
        if db is None:
            return {}, {}
        flagged = bool(self.applied_only)
        moved, planned = {}, {}
        try:
            rows = db.execute(
                "SELECT src, moved_to, verdict, label"
                + (", applied" if flagged else "")
                + ", " + self._excluded_col("classify")
                + " FROM seen")
            for r in rows:
                if flagged and not r["applied"]:
                    if r["verdict"] in ("move", "review"):
                        planned[r["src"]] = (r["verdict"], r["label"],
                                             r["excluded"])
                elif r["moved_to"]:
                    moved[r["src"]] = r["moved_to"]
        except sqlite3.Error:
            return {}, {}
        return moved, planned

    def _moved(self) -> dict:
        """src -> where the classifier moved it, for files it has moved.

        The manifest has no idea the classifier exists, so after a file is moved
        out of the library `files.dest` still points at where it used to be.
        Without this the gallery links at empty paths and every reclassified
        file renders as a broken thumbnail.
        """
        return self._classify_maps()[0]

    def _planned(self) -> dict:
        """library path -> (verdict, label) for decisions not yet carried out.

        The other half of _moved.  These files are still exactly where they
        are, so the gallery neither hides them nor pretends they have moved --
        it lists them in the view they are destined for, carrying a "pending
        move" tag, which is the only honest third option.

        An older database has no `applied` column and nothing in it is pending,
        so it yields nothing here rather than marking every file it ever saw.
        """
        return self._classify_maps()[1]

    def current_path(self, row, moved: dict | None = None) -> str:
        """Where a row's bytes actually are right now.

        The classifier's record of where it put a file is a claim about the
        past, not a fact about the present: the review folder exists precisely
        so its contents get sorted by hand afterwards.  So the recorded location
        is only believed while something is actually there -- otherwise the
        library path wins, and a file dragged back out of Review reappears in
        the gallery instead of showing up as missing forever.
        """
        moved = self._moved() if moved is None else moved
        src = row["src"]
        dest = row["dest"] if "dest" in row.keys() else None
        if dest:
            full = os.path.join(self.output, dest.replace("/", os.sep))
            elsewhere = moved.get(full)
            if elsewhere and _exists(elsewhere):
                return elsewhere
            if _exists(full):
                return full
            # `dest` is a plan, not a fact: a row is given its destination when
            # the copy is decided, and Pending is by definition the rows where
            # that copy has not happened yet.  Believing it unconditionally drew
            # every pending file as missing.  So when nothing is at the library
            # path -- not copied yet, or copied and since deleted -- fall back
            # to the source, which is where the bytes still are.
            elsewhere = moved.get(src)
            if elsewhere and _exists(elsewhere):
                return elsewhere
            return src if _exists(src) else full
        elsewhere = moved.get(src)
        return elsewhere if elsewhere and _exists(elsewhere) else src

    # -- queries -----------------------------------------------------------
    def counts(self, max_age: float = COUNT_TTL) -> dict:
        """Per-view totals for the sidebar.

        Cached briefly: counting 450k index entries takes about 440ms, and the
        sidebar is refreshed on every navigation, so recomputing each time would
        add half a second to actions that are otherwise instant.
        """
        now = time.monotonic()
        with self._lock:
            if self._counts is not None and now - self._counts_at < max_age:
                return self._counts
        out = {k: 0 for k in VIEWS}
        db = self.manifest
        if db is not None:
            for key, (_label, where, needs_cl) in VIEWS.items():
                if needs_cl or not where:
                    continue
                try:
                    out[key] = db.execute(
                        "SELECT COUNT(*) FROM files WHERE "
                        + self._view_where(key, where)).fetchone()[0]
                except sqlite3.Error:
                    out[key] = 0
            try:
                out[ND_VIEW] = db.execute(
                    "SELECT COUNT(*) FROM nd WHERE cluster IS NOT NULL"
                ).fetchone()[0]
            except sqlite3.Error:
                out[ND_VIEW] = 0        # a manifest older than the nd columns
        cl = self.classify
        if cl is not None:
            # Count only what is still sitting where the classifier left it.
            # A row whose file has gone has been dealt with by hand, and showing
            # it in the sidebar forever would make the review folder look like it
            # never empties.  The stat cost is bounded by how much the classifier
            # moved, which is the small minority of a library by design, and the
            # whole result is cached.
            #
            # A decision that has not been applied yet counts twice on purpose:
            # once in the view it is destined for, where it appears tagged, and
            # once in Pending copy/move, which is the queue of everything a
            # confirm would carry out.
            flagged = bool(self.applied_only)
            try:
                for r in cl.execute(
                        "SELECT verdict, moved_to, src, "
                        + self._excluded_col("classify")
                        + (", applied" if flagged else "")
                        + " FROM seen WHERE verdict IN ('move','review')"):
                    if flagged and not r["applied"]:
                        if not _exists(r["src"]):
                            continue
                        # Still listed under Non-photos or Manual review below,
                        # tagged as held -- but out of the Apply queue, which is
                        # the whole point of holding it.
                        if not r["excluded"]:
                            out["pending"] += 1
                    elif r["moved_to"] and not _exists(r["moved_to"]):
                        continue
                    out["nonphotos" if r["verdict"] == "move" else "review"] += 1
            except sqlite3.Error:
                pass
        with self._lock:
            self._counts, self._counts_at = out, time.monotonic()
        return out

    def _has_excluded(self, which: str) -> bool:
        """Whether one database carries the hold-back column yet.

        Asked per database, not once for both: a library can easily have a
        manifest written by this version and a classifier database written by
        the one before it, and a single flag would then name a column that only
        one of them has.

        Cached per thread beside `applied_sql`, for the same reason -- the read
        connections are thread-local, so a flag hung on `self` would be read
        against another thread's handle.
        """
        cache = getattr(self._local, "has_excluded", None)
        if cache is None:
            cache = self._local.has_excluded = {}
        if which not in cache:
            conn, table = _HELD_IN.get(which, ("manifest", "files"))
            db = self._conn(conn)
            try:
                cache[which] = db is not None and "excluded" in {
                    r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            except sqlite3.Error:
                cache[which] = False
        return cache[which]

    def _excluded_col(self, which: str) -> str:
        """`excluded`, or a constant standing in for it on an older database."""
        return "excluded" if self._has_excluded(which) else "0 AS excluded"

    def _view_where(self, view: str, where: str) -> str:
        """A view's WHERE, with held-back files taken out of the pending queue.

        Pending answers one question -- "what would Apply do?" -- so a file the
        user has held back has no business in it: leaving it there, greyed out,
        meant the count above the grid and the count on the Apply button
        disagreed, and the list still had to be read past.  Every other view
        keeps its held files and badges them, which is where the decision can be
        seen and undone.
        """
        if view == "pending" and self._has_excluded("manifest"):
            return f"({where}) AND excluded=0"
        return where

    # -- the one thing the UI decides --------------------------------------
    def set_excluded(self, refs, excluded: bool) -> dict:
        """Hold back, or release, a batch of files by handle.

        One handle addresses either half, so the caller never has to know which
        database a tile came from.

        Only ever runs the three statements below.  Nothing here interpolates a
        caller's string into SQL, and no other column is reachable from here.
        """
        want = 1 if excluded else 0
        paths = {}
        for ref in refs:
            try:
                paths[ref] = path_from_ref(ref)
            except (ValueError, UnicodeDecodeError):
                paths[ref] = None
        failed = [r for r, p in paths.items() if p is None]
        live = {r: p for r, p in paths.items() if p is not None}
        hit = set()             # refs a statement actually changed
        same = lambda p: p                                       # noqa: E731
        manifest = os.path.join(self.output, MANIFEST_NAME)

        # `nd` is written first and outside the priority chain below, because
        # it is not one of the queues a file can only be in one of -- it is an
        # annotation on the near-duplicate set, and the Near duplicates view
        # reads it back whatever *else* the same path turned out to match.
        # Folded into the chain it was shadowed by the classifier, and a
        # picture marked "don't keep" lost its badge on the next reload.
        err = None
        with _rw(manifest) as db:
            if db is not None:
                try:
                    for ref, p in live.items():
                        if db.execute("UPDATE nd SET excluded=? WHERE path=?",
                                      (want, p)).rowcount:
                            hit.add(ref)
                    db.commit()
                except sqlite3.Error as e:
                    # An older manifest has no such column.  The queues below
                    # are a separate question and still worth asking.
                    err = str(e)

        # These three are one question -- which pending decision does this
        # handle name? -- asked in priority order, because a tile's handle is
        # the path its bytes are at *now* and that is not unique across the two
        # halves.  The classifier's key is exact, so it is asked first: a
        # pending move sits inside the library and would otherwise match some
        # manifest row's destination.  The manifest's own fallback is likewise
        # pinned to copied=0, so it can only ever match a copy not yet made.
        targets = ((self._classify_db_path(),
                    (("UPDATE seen SET excluded=? WHERE src=?", same),)),
                   (manifest,
                    (("UPDATE files SET excluded=? WHERE src=?", same),
                     ("UPDATE files SET excluded=? WHERE dest=? AND copied=0",
                      self._as_dest))))
        for path, statements in targets:
            if not live:
                break
            with _rw(path) as db:
                if db is None:
                    continue
                try:
                    for ref, p in list(live.items()):
                        for sql, as_key in statements:
                            key = as_key(p)
                            if key is None:
                                continue
                            if db.execute(sql, (want, key)).rowcount:
                                hit.add(ref)
                                del live[ref]
                                break
                    db.commit()
                except sqlite3.Error as e:
                    # Locked, or written by a version without the column.  A
                    # failed tick is worth saying; a 500 is not.
                    err = str(e)
                    break
        self.invalidate()
        # Counted by file rather than by statement: one handle is one decision,
        # even when it landed in both the cluster table and a queue.
        out = {"updated": len(hit),
               "failed": failed + [r for r in live if r not in hit]}
        if err and out["failed"]:
            out["error"] = err
        return out

    def _as_dest(self, path: str):
        """`path` as the manifest spells a destination, or None if it is not
        inside the library at all."""
        root = os.path.normpath(self.output or "")
        full = os.path.normpath(path)
        if not root or not full.startswith(root + os.sep):
            return None
        return full[len(root) + 1:].replace(os.sep, "/")

    def _classify_db_path(self):
        """Where the classifier's database actually is, by the same search
        order `_conn` uses to open it."""
        for base in (self.cfg.get("nonphoto_dir"), self.cfg.get("review_dir"),
                     self.output):
            if base:
                path = os.path.join(base, CLASSIFY_NAME)
                if os.path.exists(path):
                    return path
        return None

    def pending_summary(self) -> dict:
        """What an apply would do right now: the two halves, and what is held.

        Read fresh on every call rather than from the counts cache -- it is two
        cheap aggregates, and it is the number the user is about to act on.
        """
        out = {"copy": 0, "move": 0, "excluded": 0, "bytes": 0}
        held_m = self._has_excluded("manifest")
        held_c = self._has_excluded("classify")
        ex = " AND excluded=0"
        db = self.manifest
        if db is not None:
            try:
                r = db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size),0) FROM files "
                    "WHERE action IN ('copy','sidecar') AND copied=0 "
                    "AND dest IS NOT NULL" + (ex if held_m else "")).fetchone()
                out["copy"], out["bytes"] = r[0], r[1]
                if held_m:
                    out["excluded"] += db.execute(
                        "SELECT COUNT(*) FROM files WHERE excluded=1 "
                        "AND action IN ('copy','sidecar') AND copied=0"
                    ).fetchone()[0]
            except sqlite3.Error:
                pass
        db = self.classify
        if db is not None and self._flagged:
            try:
                out["move"] = db.execute(
                    "SELECT COUNT(*) FROM seen WHERE applied=0 "
                    "AND verdict IN ('move','review')"
                    + (ex if held_c else "")).fetchone()[0]
                if held_c:
                    out["excluded"] += db.execute(
                        "SELECT COUNT(*) FROM seen "
                        "WHERE excluded=1 AND applied=0").fetchone()[0]
            except sqlite3.Error:
                pass
        return out

    def invalidate(self):
        """Drop caches and reopen, after a job has changed the databases."""
        self._counts = None
        self._folders = {}
        self.close()

    # -- the folder tree ---------------------------------------------------
    def folders(self, view="library", kind=None, q=None,
                max_age: float = FOLDER_TTL, group="folder") -> dict:
        """Every directory in `view`, with how many of its files it holds.

        Flat: each entry is a full directory path and the client nests them.
        Sending the nesting from here would mean shipping the same path
        segments once per level, and the client has to walk the list anyway to
        lay out the rows.

        Cached for longer than the sidebar counts because this one is a scan --
        the GROUP BY key is an expression over `dest`, so no index can supply
        it pre-grouped -- and unlike the counts it is not refetched on every
        navigation.
        """
        by_date = date_grouped(view, group)
        key = (view, kind or "", q or "", by_date)
        now = time.monotonic()
        with self._lock:
            hit = self._folders.get(key)
            if hit and now - hit[0] < max_age:
                return hit[1]

        if view in CLASSIFY_VIEWS:
            out = self._classify_folders(view, q)
        elif view == ND_VIEW:
            out = self._nd_folders(q)
        elif view == "pending":
            out = self._pending_folders(kind, q, by_date)
        else:
            out = self._manifest_folders(view, kind, q, by_date)
        with self._lock:
            self._folders[key] = (time.monotonic(), out)
        return out

    def _manifest_folders(self, view, kind, q, by_date=False) -> dict:
        db = self.manifest
        if db is None:
            return {"folders": [], "truncated": False,
                    "error": "No manifest yet - run a scan first."}
        label, where, _ = VIEWS.get(view, VIEWS["library"])
        clauses, params = [self._view_where(view, where)], []
        if kind in ("picture", "video"):
            clauses.append("kind = ?")
            params.append(kind)
        if q:
            clauses.append("(name LIKE ? OR src LIKE ?)")
            params += [f"%{q}%", f"%{q}%"]
        col = folder_col(view)
        if by_date:
            expr = DATE_GROUP
        elif col == "dest":
            # A row with no dest has not been placed in the library yet and has
            # no folder to sit under; the flat grid still shows it.
            clauses.append("dest IS NOT NULL AND dest <> ''")
            expr = _dir_expr("dest")
        else:
            expr = "parent"
        sql = (f"SELECT {expr} AS dir, COUNT(*) AS n FROM files "
               f"WHERE {' AND '.join(c for c in clauses if c)} "
               f"GROUP BY dir ORDER BY dir LIMIT ?")
        try:
            rows = db.execute(sql, params + [FOLDER_LIMIT + 1]).fetchall()
        except sqlite3.Error as e:
            return {"folders": [], "truncated": False, "error": str(e)}
        truncated = len(rows) > FOLDER_LIMIT
        return {"folders": [{"dir": display(r["dir"]), "count": r["n"]}
                            for r in rows[:FOLDER_LIMIT]],
                "truncated": truncated, "view": view, "label": label}

    @property
    def _flagged(self) -> bool:
        """Whether this classifier database records applied/unapplied at all."""
        return bool(self.applied_only)

    def _pending_folders(self, kind, q, by_date=False) -> dict:
        """The union of both halves of the pending queue.

        A pending copy is counted under the library folder it is going to, a
        pending move under the library folder it is still sitting in -- which
        is the same place each is drawn from in the grid.
        """
        out = self._manifest_folders("pending", kind, q, by_date)
        counts = {f["dir"]: f["count"] for f in out.get("folders", [])}
        for r in self._planned_rows(q):
            d = self._planned_group(r["src"], by_date)
            counts[d] = counts.get(d, 0) + 1
        items = sorted(counts.items())
        out["folders"] = [{"dir": display(d), "count": n}
                          for d, n in items[:FOLDER_LIMIT]]
        out["truncated"] = out.get("truncated") or len(items) > FOLDER_LIMIT
        # The manifest not being there is not an error once the classifier has
        # decided something: there is a real list to show.
        if out.get("error") and out["folders"]:
            out.pop("error")
        return out

    def _classify_where(self, view) -> str:
        """WHERE over `seen` for one of the classifier-backed views.

        Deliberately *not* narrowed to applied rows.  A verdict the classifier
        has decided but not carried out belongs in the view it is destined for,
        tagged as pending, rather than in a separate list: the question a user
        has is "what is going to be in Non-photos", and splitting the answer in
        two made them read both lists to get it.
        """
        return "verdict='move'" if view == "nonphotos" else "verdict='review'"

    @staticmethod
    def _applied(row) -> bool:
        """Whether this decision has been carried out.

        A database too old to have the column has nothing unapplied in it, so
        every row in one reads as applied.
        """
        keys = row.keys()
        return True if "applied" not in keys else bool(row["applied"])

    def _classify_path(self, view, row):
        """Where this row's file actually is, or None when it is gone.

        An unapplied row names a destination nothing has moved anything to yet,
        so there the file is still where the classifier found it.
        """
        if not self._applied(row):
            return row["src"] if _exists(row["src"]) else None
        if row["moved_to"] and not _exists(row["moved_to"]):
            return None                 # sorted by hand since the classifier ran
        return row["moved_to"] or row["src"]

    def _classify_folders(self, view, q) -> dict:
        """The classifier's own tables are small enough to group in Python.

        They only ever hold what the classifier moved or flagged, which is a
        small minority of a library by design -- and each row needs the same
        does-it-still-exist stat the sidebar counts do, which SQL cannot answer.
        """
        db = self.classify
        if db is None:
            return {"folders": [], "truncated": False,
                    "error": "No classifier results yet - run Split non-photos."}
        counts: dict[str, int] = {}
        needle = q.lower() if q else None
        try:
            rows = db.execute("SELECT src, moved_to"
                              + (", applied" if self._flagged else "")
                              + " FROM seen WHERE "
                              + self._classify_where(view)).fetchall()
        except sqlite3.Error as e:
            return {"folders": [], "truncated": False, "error": str(e)}
        for r in rows:
            path = self._classify_path(view, r)
            if path is None:
                continue
            if needle and needle not in path.lower():
                continue
            d = dirname(path)
            counts[d] = counts.get(d, 0) + 1
        items = sorted(counts.items())
        return {"folders": [{"dir": display(d), "count": n}
                            for d, n in items[:FOLDER_LIMIT]],
                "truncated": len(items) > FOLDER_LIMIT,
                "view": view, "label": VIEWS[view][0]}

    def page(self, view="library", limit=200, cursor=None, sort="date",
             desc=False, kind=None, q=None, folder=None,
             group="folder") -> dict:
        by_date = date_grouped(view, group)
        if view in CLASSIFY_VIEWS:
            return self._classify_page(view, limit, cursor, q, folder)
        if view == ND_VIEW:
            return self._nd_page(limit, cursor, q, folder)
        if view == "pending":
            return self._pending_page(limit, cursor, sort, desc, kind, q,
                                      folder, by_date)
        return self._manifest_page(view, limit, cursor, sort, desc, kind, q,
                                   folder, by_date)

    def _manifest_page(self, view, limit, cursor, sort, desc, kind, q,
                       folder, by_date=False) -> dict:
        db = self.manifest
        if db is None:
            return {"items": [], "next": None,
                    "error": "No manifest yet - run a scan first."}

        label, where, _ = VIEWS.get(view, VIEWS["library"])
        base, params = [self._view_where(view, where)], []
        if kind in ("picture", "video"):
            base.append("kind = ?")
            params.append(kind)
        if q:
            base.append("(name LIKE ? OR src LIKE ?)")
            params += [f"%{q}%", f"%{q}%"]
        if folder is not None:
            clause, extra = (_date_clause(folder) if by_date
                             else self._folder_clause(view, folder))
            base.append(clause)
            params += extra

        col = SORTS.get(sort, "ts")
        d = "DESC" if desc else "ASC"
        cols = ("SELECT id,src,name,ext,kind,size,ts,ts_source,width,height,"
                "duration,action,dup_of,dup_tier,dest,copied,"
                + self._excluded_col("manifest")
                + " FROM files")

        # A month is a short list of ids: fetch those and sort them.  Left to
        # itself SQLite walks the date index from one end until it has met
        # enough of them, which for a month at the far end is all of it.
        key_col = f"+{col}" if by_date and folder not in (None, UNCERTAIN) \
            else col

        def run(clauses, extra_params, order, want):
            sql = (f"{cols} WHERE {' AND '.join(c for c in clauses if c)} "
                   f"ORDER BY {order} LIMIT ?")
            got = db.execute(sql, params + extra_params + [want + 1]).fetchall()
            return got[:want], len(got) > want

        # Undated rows cannot share a cursor with dated ones: a row-value
        # comparison against NULL is never true, so one group or the other would
        # silently vanish from the view.  They are walked as their own phase --
        # first when ascending, last when descending, which is where SQLite
        # sorts NULLs anyway.  Putting COALESCE in the ORDER BY instead reads
        # more simply but cannot be used as an index seek key, which turned a
        # 0.1ms page into 435ms on a 500k-row manifest.
        phases = (["null", "dated"] if not desc else ["dated", "null"]) \
            if col == "ts" else ["dated"]
        phase, key, last_id = _parse_cursor(cursor, phases[0])
        if phase not in phases:
            phase = phases[0]

        rows, nxt = [], None
        idx = phases.index(phase)
        while idx < len(phases) and len(rows) < limit:
            ph = phases[idx]
            want = limit - len(rows)
            if ph == "null":
                cl = base + ["ts IS NULL"]
                pr = []
                if last_id is not None:
                    cl.append("id > ?")
                    pr.append(last_id)
                got, more = run(cl, pr, "id ASC", want)
            else:
                cl = base + (["ts IS NOT NULL"] if "null" in phases else [])
                pr = []
                if key is not None:
                    cl.append(f"({key_col}, id) {'<' if desc else '>'} (?, ?)")
                    pr += [key, last_id]
                got, more = run(cl, pr, f"{key_col} {d}, id {d}", want)

            rows += got
            if more:
                last = got[-1]
                nxt = (f"null||{last['id']}" if ph == "null"
                       else f"dated|{last[col]}|{last['id']}")
                break
            # This phase is exhausted; continue into the next one with a fresh
            # cursor rather than ending the view here.
            idx += 1
            key = last_id = None
            if idx < len(phases):
                nxt = f"{phases[idx]}||"
            else:
                nxt = None

        moved, planned = self._classify_maps()
        return {"items": [self._item(r, moved, planned) for r in rows],
                "next": nxt, "view": view, "label": label}

    # -- near duplicates ---------------------------------------------------
    def _nd_page(self, limit, cursor, q, folder) -> dict:
        """Tier-3 clusters, straight off the `nd` fingerprint table.

        Ordered by cluster and then by path, never by the sidebar's sort: the
        whole content of this view is which pictures are the same as which, and
        a date or name order would scatter every set across the grid.  The
        cursor is the (cluster, path) row value, which ix_nd_cluster serves as
        a seek.
        """
        db = self.manifest
        if db is None:
            return {"items": [], "next": None,
                    "error": "No manifest yet - run a scan first."}
        clauses, params = ["cluster IS NOT NULL"], []
        if q:
            clauses.append("path LIKE ?")
            params.append(f"%{q}%")
        if folder is not None:
            clauses.append(f"{_dir_expr('path')} = ?")
            params.append(folder.replace("\\", "/").rstrip("/"))
        if cursor:
            cl, _, last = cursor.partition("|")
            try:
                clauses.append("(cluster, path) > (?, ?)")
                params += [int(cl), last]
            except ValueError:
                pass
        try:
            rows = db.execute(
                "SELECT path,w,h,cluster,cluster_size,"
                + self._excluded_col("nd")
                + " FROM nd WHERE "
                + " AND ".join(clauses)
                + " ORDER BY cluster, path LIMIT ?", params + [limit + 1]
            ).fetchall()
        except sqlite3.Error:
            # A manifest written before the cluster columns existed.  Not an
            # error worth a red box: the view is simply empty until the
            # near-duplicate pass is run again.
            return {"items": [], "next": None, "view": ND_VIEW,
                    "label": VIEWS[ND_VIEW][0],
                    "error": "No near-duplicate clusters yet - run "
                             "Find near-duplicates."}
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": [self._nd_item(r) for r in rows],
                "next": (f"{rows[-1]['cluster']}|{rows[-1]['path']}"
                         if more and rows else None),
                "view": ND_VIEW, "label": VIEWS[ND_VIEW][0]}

    @staticmethod
    def _nd_item(r) -> dict:
        path = r["path"]
        try:
            size = os.path.getsize(lp(path))
        except OSError:
            size = None
        return {
            "id": None, "ref": ref_for(path),
            "name": display(os.path.basename(path)), "kind": "picture",
            "size": size, "ts": None, "ts_source": None,
            "width": r["w"], "height": r["h"], "duration": None,
            "action": "near", "dup_tier": 3,
            "cluster": r["cluster"], "cluster_size": r["cluster_size"],
            "src": display(path), "path": display(path),
            "exists": _exists(path),
            "pending": None, "pending_label": None,
            "excluded": bool(r["excluded"]),
        }

    def _nd_folders(self, q) -> dict:
        db = self.manifest
        if db is None:
            return {"folders": [], "truncated": False,
                    "error": "No manifest yet - run a scan first."}
        clauses, params = ["cluster IS NOT NULL"], []
        if q:
            clauses.append("path LIKE ?")
            params.append(f"%{q}%")
        try:
            rows = db.execute(
                f"SELECT {_dir_expr('path')} AS dir, COUNT(*) AS n FROM nd "
                f"WHERE {' AND '.join(clauses)} "
                f"GROUP BY dir ORDER BY dir LIMIT ?",
                params + [FOLDER_LIMIT + 1]).fetchall()
        except sqlite3.Error:
            return {"folders": [], "truncated": False,
                    "error": "No near-duplicate clusters yet - run "
                             "Find near-duplicates."}
        return {"folders": [{"dir": display(r["dir"]), "count": r["n"]}
                            for r in rows[:FOLDER_LIMIT]],
                "truncated": len(rows) > FOLDER_LIMIT,
                "view": ND_VIEW, "label": VIEWS[ND_VIEW][0]}

    # -- the pending queue -------------------------------------------------
    def _planned_rows(self, q=None, folder=None, by_date=False) -> list:
        """Every classifier decision that has been made but not carried out.

        Small by construction -- it is one dry run's worth of verdicts -- so it
        is read whole and filtered in Python rather than paged in SQL.
        """
        db = self.classify
        if db is None or not self._flagged:
            return []
        try:
            rows = db.execute(
                "SELECT src,size,verdict,label,p_photo,p_label,reason,moved_to,"
                "applied,"
                + self._excluded_col("classify")
                + " FROM seen "
                "WHERE verdict IN ('move','review') AND applied=0"
                # Held back by hand, so not something a confirm would carry
                # out.  It keeps its place -- and its badge -- in the view it
                # was decided for; this is only the queue.
                + (" AND excluded=0" if self._has_excluded("classify") else "")
                + " ORDER BY src").fetchall()
        except sqlite3.Error:
            return []
        needle = q.lower() if q else None
        want = folder.replace("\\", "/").strip("/") if folder is not None else None
        out = []
        for r in rows:
            if not _exists(r["src"]):
                continue            # dealt with by hand since the plan was made
            if needle and needle not in r["src"].lower():
                continue
            if want is not None and \
                    self._planned_group(r["src"], by_date) != want:
                continue
            out.append(r)
        return out

    def _planned_group(self, path: str, by_date: bool) -> str:
        """The folder, or the date group, a planned move is listed under.

        The classifier records no dates, so those come from the manifest row
        whose place in the library this is.
        """
        d = self.lib_rel_dir(path)
        if not by_date:
            return d
        name = path.replace("\\", "/").rpartition("/")[2]
        db = self.manifest
        r = db and db.execute(
            f"SELECT {DATE_GROUP} FROM files WHERE dest=?",
            (f"{d}/{name}" if d else name,)).fetchone()
        return r[0] if r else UNCERTAIN

    def lib_rel_dir(self, path: str) -> str:
        """A planned file's folder in the same spelling `files.dest` uses.

        The two halves of the pending queue name the same folder differently --
        the manifest stores a path relative to the library root, the classifier
        an absolute one -- so they have to be brought into one spelling before
        the tree can add their counts together or a folder click can filter
        both.  A file outside the library root keeps its absolute directory,
        which is a folder of its own rather than a wrong match.
        """
        d = dirname(path)
        root = dirname(os.path.join(self.output, "x")) if self.output else ""
        root = root.replace("\\", "/").rstrip("/")
        if root and (d == root or d.startswith(root + "/")):
            return d[len(root):].strip("/")
        return d

    def _pending_page(self, limit, cursor, sort, desc, kind, q, folder,
                      by_date=False) -> dict:
        """Everything a confirm would act on: pending copies and pending moves.

        Two different operations out of two different databases, in one view,
        because from where the user sits they are one queue -- "what has been
        decided and not done".  Having just run both plans, this is the whole
        of what is about to happen.

        The moves come first and as one block.  They are a single dry run's
        worth of files, so they cannot push the copies off the end of a page,
        and putting the small, freshly-decided half first is what makes the
        view answer the question it is opened with.
        """
        phase, _, rest = (cursor or "").partition("|")
        items, nxt = [], None
        if phase != "copy":
            rows = self._planned_rows(q, folder, by_date)
            if phase == "plan" and rest:
                rows = [r for r in rows if r["src"] > rest]
            page = rows[:limit]
            for r in page:
                # A planned move is shown in the view it is destined for, so it
                # is built the same way here -- one tile, one meaning.
                view = "nonphotos" if r["verdict"] == "move" else "review"
                it = self._classify_item(view, r)
                if it is not None:
                    items.append(it)
            if len(rows) > limit:
                return {"items": items, "next": f"plan|{page[-1]['src']}",
                        "view": "pending", "label": VIEWS["pending"][0]}
            rest = ""               # the copies start from their beginning

        copies = self._manifest_page("pending", max(1, limit - len(items)),
                                     rest or None, sort, desc, kind, q, folder,
                                     by_date)
        items += copies.get("items", [])
        nxt = f"copy|{copies['next']}" if copies.get("next") else None
        out = {"items": items, "next": nxt, "view": "pending",
               "label": VIEWS["pending"][0]}
        if copies.get("error") and not items:
            out["error"] = copies["error"]
        return out

    @staticmethod
    def _folder_clause(view, folder):
        """Restrict a page to the files sitting *directly* in `folder`.

        Written as a range rather than a LIKE or a rtrim() equality so SQLite
        can seek: LIKE only uses an index under case_sensitive_like, and the
        rtrim() expression cannot be an index key at all, which would turn
        every page of an expanded folder into a full scan of the view.
        """
        d = folder.replace("\\", "/").strip("/")
        if folder_col(view) == "parent":
            return "parent = ?", [folder]
        if not d:
            # The library root itself: a dest with no separator left in it.
            return "dest IS NOT NULL AND dest <> '' AND instr(dest, '/') = 0", []
        # '0' is the byte after '/', so [d + "/", d + "0") is exactly d's
        # subtree; instr() over what follows the prefix then drops grandchildren.
        return ("dest >= ? AND dest < ? AND instr(substr(dest, ?), '/') = 0",
                [d + "/", d + "0", len(d) + 2])

    def _item(self, r, moved, planned=None) -> dict:
        path = self.current_path(r, moved)
        # A decision the classifier has made but not carried out.  Keyed on the
        # path the file is at now, which is what the classifier recorded and
        # what current_path resolves to while nothing has moved it.
        plan = (planned or {}).get(path)
        return {
            "id": r["id"],
            "ref": ref_for(path),
            "name": display(r["name"]),
            "kind": r["kind"],
            "size": r["size"],
            "ts": r["ts"],
            "ts_source": r["ts_source"],
            "width": r["width"],
            "height": r["height"],
            "duration": r["duration"],
            "action": r["action"],
            "dup_tier": r["dup_tier"],
            "dest": r["dest"],
            "copied": bool(r["copied"]),
            "src": display(r["src"]),
            "path": display(path),
            "exists": _exists(path),
            "pending": plan[0] if plan else None,
            "pending_label": plan[1] if plan else None,
            # A pending move carries the classifier's flag, a pending copy the
            # manifest's -- a tile is held if either half says so.
            "excluded": bool(plan[2] if plan else r["excluded"]),
        }

    def _classify_page(self, view, limit, cursor, q, folder=None) -> dict:
        db = self.classify
        if db is None:
            return {"items": [], "next": None,
                    "error": "No classifier results yet - run Split non-photos."}
        clauses, params = [self._classify_where(view)], []
        if q:
            clauses.append("src LIKE ?")
            params.append(f"%{q}%")
        if folder is not None:
            # The folder has to come from the same column the listing shows, or
            # clicking a folder in the tree returns nothing: a decision that has
            # not been applied is still at its source, an applied one is at the
            # destination it was moved to.
            placed = "COALESCE(NULLIF(moved_to, ''), src)"
            expr = _dir_expr(f"CASE WHEN applied=0 THEN src ELSE {placed} END"
                             if self._flagged else placed)
            clauses.append(f"{expr} = ?")
            params.append(folder.replace("\\", "/").rstrip("/"))
        if cursor:
            clauses.append("src > ?")
            params.append(cursor)
        rows = db.execute(
            f"SELECT src,size,verdict,label,p_photo,p_label,reason,moved_to"
            + (",applied" if self._flagged else "")
            + "," + self._excluded_col("classify")
            + f" FROM seen WHERE {' AND '.join(clauses)} ORDER BY src LIMIT ?",
            params + [limit + 1]).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": [i for i in (self._classify_item(view, r) for r in rows)
                          if i is not None],
                "next": rows[-1]["src"] if more and rows else None,
                "view": view, "label": VIEWS[view][0]}

    def _classify_item(self, view, r) -> dict | None:
        """One tile from a `seen` row, or None when its file is gone."""
        path = self._classify_path(view, r)
        if path is None:
            return None
        waiting = not self._applied(r)
        return {
            "id": None, "ref": ref_for(path),
            "name": display(os.path.basename(path)), "kind": "picture",
            "size": r["size"], "ts": None, "ts_source": None,
            "width": None, "height": None, "duration": None,
            "action": r["verdict"], "label": r["label"],
            "p_photo": r["p_photo"], "p_label": r["p_label"],
            "reason": display(r["reason"]), "src": display(r["src"]),
            "path": display(path),
            "exists": _exists(path),
            # The same tag the Deduplicated view puts on these files, so a tile
            # means the same thing in whichever view it is seen.
            "pending": r["verdict"] if waiting else None,
            "pending_label": r["label"] if waiting else None,
            "excluded": bool(r["excluded"]),
        }

    def detail(self, file_id: int) -> dict | None:
        db = self.manifest
        if db is None:
            return None
        r = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if r is None:
            return None
        moved, planned = self._classify_maps()
        item = self._item(r, moved, planned)
        item["ts_note"] = r["ts_note"]
        item["sha256"] = r["sha256"]
        item["exif_count"] = r["exif_count"]
        if r["dup_of"]:
            k = db.execute("SELECT src,dest,name FROM files WHERE id=?",
                           (r["dup_of"],)).fetchone()
            if k:
                item["duplicate_of"] = {"src": k["src"], "dest": k["dest"],
                                        "name": k["name"]}
        cl = self.classify
        if cl is not None:
            v = cl.execute("SELECT verdict,label,p_photo,p_label,reason "
                           "FROM seen WHERE src=?" + self.applied_only,
                           (item["path"],)).fetchone()
            if v:
                item["classification"] = dict(v)
        return item

    def path_for(self, file_id: int) -> str | None:
        db = self.manifest
        if db is None:
            return None
        r = db.execute("SELECT src,dest FROM files WHERE id=?",
                       (file_id,)).fetchone()
        return self.current_path(r) if r else None
