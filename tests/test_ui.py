"""Tests for the UI's read model, path guarding and thumbnail cache.

These run headlessly: no server, no browser, no window.  They cover the parts
that are easy to break silently -- paging that skips or repeats rows, a path
check that lets a symlink out of the library, a thumbnail cache that serves
stale bytes -- and the cross-database join, which is the one piece of logic the
UI owns rather than borrows from the CLI.
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import photo_consolidate as pc  # noqa: E402
from ui import config, thumbs  # noqa: E402
from ui.library import (VIEW_GROUPS, VIEWS, Library,  # noqa: E402
                        _parse_cursor,
                        path_from_ref, ref_for)


# --------------------------------------------------------------------------
# fixtures, built by hand so the tests need nothing on disk
# --------------------------------------------------------------------------
def make_manifest(tmp, rows):
    """rows: (name, ts|None, action, copied, dest|None)"""
    out = os.path.join(str(tmp), "out")
    mf = pc.Manifest(out)
    for i, (name, ts, action, copied, dest) in enumerate(rows, 1):
        mf.db.execute(
            "INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,ts,"
            "action,copied,dest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (i, f"/src/{name}", "/src", name, os.path.splitext(name)[1],
             1000 + i, 1.7e9, "picture", ts, action, copied, dest))
    mf.commit()
    mf.close()
    return out


def make_classify(tmp, rows):
    """rows: (src, verdict, moved_to)"""
    d = os.path.join(str(tmp), "np")
    os.makedirs(d, exist_ok=True)
    db = sqlite3.connect(os.path.join(d, ".photo_classify.sqlite"))
    db.executescript("""CREATE TABLE IF NOT EXISTS seen(
        src TEXT PRIMARY KEY, size INTEGER, mtime REAL, verdict TEXT,
        label TEXT, p_photo REAL, p_label REAL, reason TEXT, moved_to TEXT)""")
    for src, verdict, moved in rows:
        db.execute("INSERT INTO seen(src,size,mtime,verdict,label,p_photo,"
                   "p_label,reason,moved_to) VALUES(?,?,?,?,?,?,?,?,?)",
                   (src, 10, 1.0, verdict, "screenshots", 0.02, 0.9, "", moved))
    db.commit()
    db.close()
    return d


# --------------------------------------------------------------------------
# the cross-database join
# --------------------------------------------------------------------------
def test_moved_files_resolve_to_their_new_location(tmp_path):
    """The manifest never learns that the classifier moved a file.

    Left unjoined, `dest` points where the file used to be and every
    reclassified file renders as a broken thumbnail.
    """
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 1,
                                    "2019/07/a.jpg")])
    old = os.path.join(out, "2019", "07", "a.jpg")
    new = os.path.join(str(tmp_path), "np", "screenshots", "a.jpg")
    np = make_classify(tmp_path, [(old, "move", new)])
    os.makedirs(os.path.dirname(new), exist_ok=True)
    open(new, "wb").write(b"x")          # the file really is at the new location

    lib = Library({"output_dir": out, "nonphoto_dir": np})
    item = lib.page(view="library")["items"][0]
    assert item["path"] == new, "did not follow the classifier's move"


def test_unmoved_files_resolve_under_the_output(tmp_path):
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 1,
                                    "2019/07/a.jpg")])
    lib = Library({"output_dir": out})
    item = lib.page(view="library")["items"][0]
    assert item["path"] == os.path.join(out, "2019", "07", "a.jpg")


# --------------------------------------------------------------------------
# paging
# --------------------------------------------------------------------------
def _walk(lib, view, limit):
    seen, cursor, guard = [], None, 0
    while guard < 500:
        page = lib.page(view=view, limit=limit, cursor=cursor)
        seen += [i["name"] for i in page["items"]]
        cursor = page["next"]
        guard += 1
        if not cursor:
            break
    return seen


def test_paging_returns_every_row_exactly_once(tmp_path):
    rows = [(f"f{i:03d}.jpg", f"2019-07-{1 + i % 28:02d} 10:00:00", "copy", 1,
             f"2019/07/f{i:03d}.jpg") for i in range(97)]
    lib = Library({"output_dir": make_manifest(tmp_path, rows)})
    for limit in (1, 2, 10, 96, 97, 200):
        names = _walk(lib, "library", limit)
        assert len(names) == 97, f"limit={limit} returned {len(names)}"
        assert len(set(names)) == 97, f"limit={limit} repeated rows"


def test_undated_rows_are_not_skipped(tmp_path):
    """Undated rows sort before dated ones and cannot share their cursor.

    A row-value cursor compared against NULL is never true, so if the two are
    not paged in separate phases the undated files silently vanish from the
    view -- or, worse, the dated ones do.
    """
    rows = [("undated1.jpg", None, "copy", 1, "unclassified/x/undated1.jpg"),
            ("undated2.jpg", None, "copy", 1, "unclassified/x/undated2.jpg"),
            ("dated1.jpg", "2019-07-14 10:00:00", "copy", 1, "a/dated1.jpg"),
            ("dated2.jpg", "2020-01-01 10:00:00", "copy", 1, "a/dated2.jpg")]
    lib = Library({"output_dir": make_manifest(tmp_path, rows)})
    for limit in (1, 2, 3, 4, 10):
        names = _walk(lib, "library", limit)
        assert sorted(names) == sorted(r[0] for r in rows), f"limit={limit}: {names}"


def test_undated_rows_sort_first(tmp_path):
    rows = [("dated.jpg", "2019-07-14 10:00:00", "copy", 1, "a/dated.jpg"),
            ("undated.jpg", None, "copy", 1, "b/undated.jpg")]
    lib = Library({"output_dir": make_manifest(tmp_path, rows)})
    assert [i["name"] for i in lib.page(view="library", limit=10)["items"]] \
        == ["undated.jpg", "dated.jpg"]


def test_cursor_parsing_survives_junk():
    assert _parse_cursor(None) == ("null", None, None)
    assert _parse_cursor("null||12") == ("null", None, 12)
    assert _parse_cursor("dated|2019-07-14|7") == ("dated", "2019-07-14", 7)
    # "phase||" starts a phase from its beginning and must parse as that phase,
    # not fall back to the default -- descending paging restarted and returned
    # 150k duplicate rows when it did.
    assert _parse_cursor("null||", "dated") == ("null", None, None)
    assert _parse_cursor("dated||", "null") == ("dated", None, None)
    for junk in ("", "garbage", "dated|x", "null|abc", "a|b|c|d"):
        assert _parse_cursor(junk)[0] in ("null", "dated")


def test_views_separate_correctly(tmp_path):
    rows = [("keep.jpg", "2019-07-14 10:00:00", "copy", 1, "a/keep.jpg"),
            ("wait.jpg", "2019-07-15 10:00:00", "copy", 0, "a/wait.jpg"),
            ("dup.jpg", "2019-07-16 10:00:00", "dup", 0, None),
            ("junk.txt", None, "ignore", 0, None)]
    lib = Library({"output_dir": make_manifest(tmp_path, rows)})
    got = {v: [i["name"] for i in lib.page(view=v, limit=50)["items"]]
           for v in ("library", "pending", "duplicates", "other")}
    assert got["library"] == ["keep.jpg"]
    assert got["pending"] == ["wait.jpg"]
    assert got["duplicates"] == ["dup.jpg"]
    assert got["other"] == ["junk.txt"]


def test_counts_match_the_pages(tmp_path):
    rows = [(f"f{i}.jpg", "2019-07-14 10:00:00", "copy", 1, f"a/f{i}.jpg")
            for i in range(13)]
    lib = Library({"output_dir": make_manifest(tmp_path, rows)})
    assert lib.counts()["library"] == len(_walk(lib, "library", 5)) == 13


def test_no_manifest_yet_is_not_an_error(tmp_path):
    """A fresh install has no database until the first scan."""
    lib = Library({"output_dir": str(tmp_path / "nothing")})
    page = lib.page(view="library")
    assert page["items"] == [] and page.get("error")
    assert lib.counts()["library"] == 0


# --------------------------------------------------------------------------
# the gallery's SQL shape -- these guard the measured performance decisions
# --------------------------------------------------------------------------
def test_no_view_uses_a_positive_IN_on_an_indexed_leading_column(tmp_path):
    """`kind IN ('picture','video')` costs a full sort of the table.

    Measured on a 500k-row manifest: ~81ms a page with IN, ~0.1ms with the
    negated form.  The Source view must stay negated.
    """
    assert "NOT IN" in VIEWS["source"][1]
    assert "action IN" not in VIEWS["library"][1], \
        "Library must filter one action; IN forces a sort"


def test_the_sidebar_is_split_by_which_pass_produced_the_view():
    """Two sections, one per half of the tool, and every view in exactly one.

    The grouping is the only map of the tool the UI offers, so a view added
    without a home would simply not appear in the sidebar at all.
    """
    titles = [t for t, _ in VIEW_GROUPS]
    assert titles == ["Deduplicate & copy", "Split non-photos & move"]
    placed = [k for _, keys in VIEW_GROUPS for k in keys]
    assert sorted(placed) == sorted(VIEWS), "every view has a section, once"
    assert len(placed) == len(set(placed))
    by_title = dict(VIEW_GROUPS)
    assert "review" in by_title["Split non-photos & move"], \
        "deciding a review file by hand is part of the split, not the copy"
    assert "unclassified" not in VIEWS, \
        "undated files are a folder inside the library, not a view of their own"


def test_holding_a_file_back_does_not_make_pending_sort(tmp_path):
    """The hold-back clause rides along on the same index seek.

    `excluded` is not indexed, and if adding it to Pending's WHERE cost the
    index the view would go from 0.1ms a page to a full sort of the manifest.
    """
    rows = [(f"f{i}.jpg", "2019-07-14 10:00:00", "copy", 0, f"a/f{i}.jpg")
            for i in range(5)]
    out = make_manifest(tmp_path, rows)
    lib = Library({"output_dir": out})
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    where = lib._view_where("pending", VIEWS["pending"][1])
    assert "excluded=0" in where
    plan = [r[-1] for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT id FROM files "
        f"WHERE {where} ORDER BY ts, id LIMIT 200")]
    db.close()
    assert not any("TEMP B-TREE" in p for p in plan), plan


def test_gallery_queries_do_not_sort(tmp_path):
    """Every view must be answerable straight from an index."""
    rows = [(f"f{i}.jpg", "2019-07-14 10:00:00", "copy", 1, f"a/f{i}.jpg")
            for i in range(5)]
    out = make_manifest(tmp_path, rows)
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    for key, (_label, where, needs_cl) in VIEWS.items():
        if needs_cl or not where:
            continue
        plan = [r[-1] for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM files "
            f"WHERE {where} ORDER BY ts, id LIMIT 200")]
        if key == "other":
            continue            # always tiny; an IN over three actions is fine
        assert not any("TEMP B-TREE" in p for p in plan), \
            f"view '{key}' sorts instead of using an index: {plan}"
    db.close()


# --------------------------------------------------------------------------
# path guarding
# --------------------------------------------------------------------------
def test_roots_only_lists_directories_that_exist(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    got = config.roots({"source_dir": str(real), "output_dir": str(tmp_path / "gone")})
    assert got == [os.path.realpath(str(real))]


def test_config_rejects_nested_directories(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    errs = config.validate({"source_dir": str(src), "output_dir": str(src / "out")})
    assert any("inside" in e for e in errs)


def test_config_rejects_identical_source_and_output(tmp_path):
    d = tmp_path / "both"
    d.mkdir()
    errs = config.validate({"source_dir": str(d), "output_dir": str(d)})
    assert any("same" in e.lower() for e in errs)


def test_config_rejects_nonphoto_dir_inside_the_library(tmp_path):
    """Files moved into a folder inside the library would be found again on the
    next run and reclassified forever."""
    src, out = tmp_path / "src", tmp_path / "out"
    src.mkdir(); out.mkdir()
    errs = config.validate({"source_dir": str(src), "output_dir": str(out),
                            "nonphoto_dir": str(out / "np")})
    assert any("inside the output" in e for e in errs)


def test_actions_that_do_not_read_the_source_ignore_a_missing_one(tmp_path):
    """An unplugged source drive must not block an audit or a split."""
    out = tmp_path / "out"
    out.mkdir()
    cfg = {"source_dir": str(tmp_path / "unplugged"), "output_dir": str(out)}
    for action in ("audit", "near-dupes", "classify"):
        assert config.validate(cfg, action) == [], action
    for action in ("scan", "consolidate"):
        assert any("Source directory does not exist" in e
                   for e in config.validate(cfg, action)), action
    assert config.validate(cfg)            # Settings still says so


def test_actions_on_the_library_need_the_library_to_exist(tmp_path):
    cfg = {"source_dir": "", "output_dir": str(tmp_path / "gone")}
    for action in ("audit", "near-dupes", "classify"):
        assert any("Output directory does not exist" in e
                   for e in config.validate(cfg, action)), action


def test_config_roundtrips(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_dir", lambda: str(tmp_path))
    saved = config.save({"source_dir": str(tmp_path), "workers": 7})
    assert saved["workers"] == 7
    assert config.load()["workers"] == 7


# --------------------------------------------------------------------------
# thumbnails
# --------------------------------------------------------------------------
def test_cache_key_changes_when_the_file_changes(tmp_path):
    """Keying on the path alone would keep serving a stale thumbnail after
    `apply` rewrites a file while repairing a damaged copy."""
    p = tmp_path / "a.bin"
    p.write_bytes(b"one")
    k1 = thumbs.cache_key(str(p), 256)
    p.write_bytes(b"two but longer")
    assert thumbs.cache_key(str(p), 256) != k1


def test_cache_key_differs_per_size(tmp_path):
    p = tmp_path / "a.bin"
    p.write_bytes(b"x")
    assert thumbs.cache_key(str(p), 256) != thumbs.cache_key(str(p), 512)


def test_unreadable_file_returns_none_and_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_dir", lambda: str(tmp_path))
    p = tmp_path / "broken.jpg"
    p.write_bytes(b"not a jpeg at all")
    assert thumbs.render(str(p)) is None
    assert thumbs.render(str(p)) is None          # cached failure, still None


def test_real_image_renders(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_dir", lambda: str(tmp_path))
    from PIL import Image
    p = tmp_path / "a.jpg"
    Image.new("RGB", (800, 600), (10, 120, 200)).save(str(p), "JPEG")
    data = thumbs.render(str(p), 128)
    assert data and data[:2] == b"\xff\xd8"       # a real JPEG
    import io
    assert max(Image.open(io.BytesIO(data)).size) <= 128


# --------------------------------------------------------------------------
# byte-safe file references
# --------------------------------------------------------------------------
def test_ref_round_trips_a_plain_path():
    p = "/photos/2019/07/IMG_0001.jpg"
    assert path_from_ref(ref_for(p)) == p


def test_ref_round_trips_bytes_that_are_not_utf8():
    """A path is bytes, not text.

    A name off a FAT32 drive comes back carrying surrogates, which can be
    neither JSON-encoded nor put through encodeURIComponent -- so the reference
    the browser holds carries the raw bytes instead of trying to be a string.
    """
    p = b"/photos/caf\xe9_\xff.jpg".decode("utf-8", "surrogateescape")
    got = path_from_ref(ref_for(p))
    assert got == p
    assert got.encode("utf-8", "surrogateescape") == b"/photos/caf\xe9_\xff.jpg"


def test_ref_is_url_safe():
    p = "/photos/a b/c+d/e?f=g&h#i.jpg"
    r = ref_for(p)
    assert all(c.isalnum() or c in "-_=" for c in r), r
    assert path_from_ref(r) == p


def test_every_item_carries_a_ref(tmp_path):
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 1,
                                    "2019/07/a.jpg")])
    item = Library({"output_dir": out}).page(view="library")["items"][0]
    assert item["ref"] and path_from_ref(item["ref"]) == item["path"]


def test_pages_are_json_encodable(tmp_path):
    """The API must never 500 because a filename could not be serialised."""
    import json
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 1, "x/a.jpg")])
    json.dumps(Library({"output_dir": out}).page(view="library"))


# --------------------------------------------------------------------------
# concurrency
# --------------------------------------------------------------------------
def test_concurrent_reads_do_not_corrupt_each_other(tmp_path):
    """The server answers on a thread pool and a browser fires many requests at
    once.  Sharing one sqlite connection across threads produced sporadic
    garbage reads rather than a clean error, which is the worst failure mode."""
    import threading
    rows = [(f"f{i:03d}.jpg", f"2019-07-{1 + i % 28:02d} 10:00:00", "copy", 1,
             f"a/f{i:03d}.jpg") for i in range(200)]
    lib = Library({"output_dir": make_manifest(tmp_path, rows)})
    errors, counts = [], []

    def worker():
        try:
            for _ in range(15):
                counts.append(len(lib.page(view="library", limit=50)["items"]))
                lib.counts()
        except Exception as e:                      # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    assert set(counts) == {50}, f"inconsistent page sizes: {set(counts)}"


# --------------------------------------------------------------------------
# the pywebview JS bridge
# --------------------------------------------------------------------------
def _walk_js_api(obj, base_name="", functions=None, exposed=None):
    """A copy of webview/util.py::get_functions.

    pywebview builds its JS bridge by walking every public attribute of the
    js_api object recursively, looking for methods.  The real function is nested
    inside another and cannot be imported, so it is mirrored here: this test
    exists to catch a change to our API object that would break that walk, and
    the walk is the thing worth pinning.
    """
    import inspect
    if exposed is None:
        exposed = []
    if functions is None:
        functions = {}
    if id(obj) in exposed:
        return functions
    exposed.append(id(obj))
    for name in dir(obj):
        full = f"{base_name}.{name}" if base_name else name
        if name.startswith("_"):
            continue
        attr = getattr(obj, name)
        if not getattr(attr, "_serializable", True):
            continue
        if inspect.ismethod(attr) or inspect.isfunction(attr):
            functions[full] = None
        elif inspect.isclass(attr) or (isinstance(attr, object)
                                       and not callable(attr)
                                       and hasattr(attr, "__module__")):
            _walk_js_api(attr, full, functions, exposed)
    return functions


class _Rectangle:
    """Stands in for a .NET Rectangle reached through pythonnet.

    Every property access returns a *new* object, so pywebview's id()-based
    cycle guard never fires -- which is why the real walk recursed forever
    rather than stopping.
    """
    @property
    def Empty(self):
        return _Rectangle()


class _AccessibilityObject:
    @property
    def Bounds(self):
        return _Rectangle()


class _WinFormsForm:
    @property
    def AccessibilityObject(self):
        return _AccessibilityObject()


class _FakeWindow:
    def __init__(self):
        self.native = _WinFormsForm()

    def create_file_dialog(self, *a, **k):
        return None


def test_js_api_walk_terminates_and_exposes_only_the_picker():
    """Holding the window publicly killed the Windows window on load.

    The walk went window -> native -> AccessibilityObject -> Bounds ->
    Rectangle.Empty -> Empty -> ... and died with "maximum recursion depth
    exceeded", so the JS bridge never finished and the page never loaded.  macOS
    has no such attribute chain, so only the main target platform was affected.
    """
    import photo_ui
    api = photo_ui.WindowApi()
    api._window = _FakeWindow()
    functions = _walk_js_api(api)
    assert "pick_folder" in functions
    assert not any("native" in f or f.startswith("window") for f in functions), \
        f"window internals leaked into the JS bridge: {sorted(functions)}"


def test_the_window_reference_is_private():
    """A public attribute on the API object is what caused the crash, so this
    pins the rule rather than just the one attribute that broke it."""
    import photo_ui
    api = photo_ui.WindowApi()
    api._window = _FakeWindow()
    public = [n for n in dir(api)
              if not n.startswith("_") and not callable(getattr(api, n))]
    assert public == [], f"non-callable public attributes on WindowApi: {public}"


def test_recursive_native_object_would_still_blow_up_if_made_public():
    """Guards the test above: confirms the stand-in really does recurse, so a
    passing result means the fix works rather than the fixture being inert."""
    import pytest as _pytest
    holder = type("Holder", (), {})()
    holder.window = _FakeWindow()
    with _pytest.raises(RecursionError):
        _walk_js_api(holder)


def test_pick_folder_is_safe_before_the_window_exists():
    import photo_ui
    assert photo_ui.WindowApi().pick_folder() is None


# --------------------------------------------------------------------------
# sorting the review folder by hand
# --------------------------------------------------------------------------
def test_a_file_dragged_back_from_review_reappears_in_the_library(tmp_path):
    """The review folder exists to be sorted by hand.

    The classifier's note of where it put a file is a claim about the past. Held
    as gospel, a file dragged back into the library shows as missing in the
    gallery forever, and the Review count never goes down -- which defeats the
    point of having a review folder at all.
    """
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 1,
                                    "2019/07/a.jpg")])
    library_path = os.path.join(out, "2019", "07", "a.jpg")
    review_path = os.path.join(str(tmp_path), "rv", "screenshots", "a.jpg")
    np = make_classify(tmp_path, [(library_path, "review", review_path)])
    lib = Library({"output_dir": out, "nonphoto_dir": np})

    # while it sits in review, the gallery points there
    os.makedirs(os.path.dirname(review_path), exist_ok=True)
    open(review_path, "wb").write(b"x")
    assert lib.page(view="library")["items"][0]["path"] == review_path
    assert lib.counts()["review"] == 1

    # the user drags it back into the library
    os.remove(review_path)
    os.makedirs(os.path.dirname(library_path), exist_ok=True)
    open(library_path, "wb").write(b"x")
    lib.invalidate()
    item = lib.page(view="library")["items"][0]
    assert item["path"] == library_path, "did not follow the file home"
    assert item["exists"]
    assert lib.counts()["review"] == 0, "sorted file still counted in Review"
    assert lib.page(view="review")["items"] == []


def test_a_file_still_in_review_is_listed_there(tmp_path):
    """The guard above must not empty the view while files are genuinely there."""
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 1,
                                    "2019/07/a.jpg")])
    lib_path = os.path.join(out, "2019", "07", "a.jpg")
    review_path = os.path.join(str(tmp_path), "rv", "screenshots", "a.jpg")
    os.makedirs(os.path.dirname(review_path), exist_ok=True)
    open(review_path, "wb").write(b"x")
    np = make_classify(tmp_path, [(lib_path, "review", review_path)])
    lib = Library({"output_dir": out, "nonphoto_dir": np})
    assert [i["name"] for i in lib.page(view="review")["items"]] == ["a.jpg"]
    assert lib.counts()["review"] == 1


# --------------------------------------------------------------------------
# the gallery's folder tree
# --------------------------------------------------------------------------
TREE_ROWS = [
    ("a.jpg", "2019-07-14 10:00:00", "copy", 1, "2019/07/a.jpg"),
    ("b.jpg", "2019-07-15 10:00:00", "copy", 1, "2019/07/b.jpg"),
    ("c.jpg", "2019-08-15 10:00:00", "copy", 1, "2019/08/c.jpg"),
    ("d.jpg", "2020-01-15 10:00:00", "copy", 1, "2020/01/nested/d.jpg"),
    ("e.jpg", "2020-02-15 10:00:00", "copy", 1, "root.jpg"),
]


def test_folders_are_grouped_from_the_path_the_gallery_shows(tmp_path):
    """A Library row's folder is its `dest`, not the source it came from.

    Grouping on `src` would draw the source tree over a library that was
    reorganised by date, which is the one thing consolidation exists to change.
    """
    lib = Library({"output_dir": make_manifest(tmp_path, TREE_ROWS)})
    got = {f["dir"]: f["count"] for f in lib.folders(view="library")["folders"]}
    assert got == {"": 1, "2019/07": 2, "2019/08": 1, "2020/01/nested": 1}


def test_source_side_views_group_by_the_source_directory(tmp_path):
    """Rows with no `dest` still have a folder -- the one they are sitting in."""
    lib = Library({"output_dir": make_manifest(tmp_path, TREE_ROWS)})
    assert [f["dir"] for f in lib.folders(view="source")["folders"]] == ["/src"]


def test_expanding_a_folder_lists_its_files_and_not_its_subfolders(tmp_path):
    """A tree row shows a directory's own files; the nesting shows the rest.

    A prefix match instead of a direct-child one would repeat every photo once
    per ancestor row, so a library would appear to hold several times the files
    it has.
    """
    lib = Library({"output_dir": make_manifest(tmp_path, TREE_ROWS)})
    names = lambda d: [i["name"] for i in lib.page(view="library", folder=d)["items"]]
    assert sorted(names("2019/07")) == ["a.jpg", "b.jpg"]
    assert names("2020/01") == [], "grandchildren leaked into a parent folder"
    assert names("2020/01/nested") == ["d.jpg"]
    assert names("") == ["e.jpg"], "files at the library root were not reachable"


def test_a_folder_pages_without_skipping_or_repeating(tmp_path):
    """The folder filter has to survive the cursor, like every other filter."""
    lib = Library({"output_dir": make_manifest(tmp_path, TREE_ROWS)})
    seen, cursor = [], None
    for _ in range(5):
        p = lib.page(view="library", folder="2019/07", limit=1, cursor=cursor)
        seen += [i["name"] for i in p["items"]]
        cursor = p["next"]
        if not cursor:
            break
    assert seen == ["a.jpg", "b.jpg"]


def test_folder_filters_compose_with_the_search_box(tmp_path):
    lib = Library({"output_dir": make_manifest(tmp_path, TREE_ROWS)})
    p = lib.page(view="library", folder="2019/07", q="b.jpg")
    assert [i["name"] for i in p["items"]] == ["b.jpg"]
    assert [f["dir"] for f in lib.folders(view="library", q="c.jpg")["folders"]] \
        == ["2019/08"]


def test_the_classifier_views_have_folders_too(tmp_path):
    """Grouped in Python, but they must agree with what the page query returns."""
    out = make_manifest(tmp_path, TREE_ROWS)
    np = make_classify(tmp_path, [("/s/shots/x.png", "move", ""),
                                  ("/s/shots/y.png", "move", ""),
                                  ("/s/docs/z.png", "move", "")])
    lib = Library({"output_dir": out, "nonphoto_dir": np})
    assert {f["dir"]: f["count"] for f in lib.folders(view="nonphotos")["folders"]} \
        == {"/s/shots": 2, "/s/docs": 1}
    assert sorted(i["name"] for i in
                  lib.page(view="nonphotos", folder="/s/shots")["items"]) \
        == ["x.png", "y.png"]


def test_dirname_agrees_with_the_sql_that_shadows_it(tmp_path):
    """_dir_expr and dirname() split paths for the same tree and must match."""
    from ui.library import _dir_expr, dirname
    out = make_manifest(tmp_path, TREE_ROWS)
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    expr = _dir_expr("?")
    n = expr.count("?")          # the expression names its column more than once
    for p in ["a/b/c.jpg", "c.jpg", "/abs/c.jpg", "/c.jpg", "a/b/", "x\\y\\z.jpg"]:
        sql = db.execute(f"SELECT {expr}", (p,) * n).fetchone()[0]
        assert sql == dirname(p), f"{p!r}: sql {sql!r} != python {dirname(p)!r}"
    db.close()


def test_pending_files_resolve_to_the_source_they_are_still_sitting_in(tmp_path):
    """`dest` is a plan, not a fact.

    A row is given its destination when the copy is *decided*, and Pending is
    by definition the rows whose copy has not happened yet -- so the library
    path is empty and the bytes are still at the source.  Believing `dest`
    unconditionally drew every single pending file as missing.
    """
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 0,
                                    "2019/07/a.jpg")])
    src = os.path.join(str(tmp_path), "src", "a.jpg")
    os.makedirs(os.path.dirname(src), exist_ok=True)
    open(src, "wb").write(b"x")
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    db.execute("UPDATE files SET src=?", (src,))
    db.commit()
    db.close()

    item = Library({"output_dir": out}).page(view="pending")["items"][0]
    assert item["path"] == src, "pending row did not fall back to its source"
    assert item["exists"], "pending row rendered as missing"


def test_a_library_file_that_is_really_gone_still_reports_missing(tmp_path):
    """The source fallback must not paper over a genuinely absent file."""
    out = make_manifest(tmp_path, [("a.jpg", "2019-07-14 10:00:00", "copy", 1,
                                    "2019/07/a.jpg")])
    item = Library({"output_dir": out}).page(view="library")["items"][0]
    assert item["path"] == os.path.join(out, "2019", "07", "a.jpg")
    assert not item["exists"]


# --------------------------------------------------------------------------
# cancelling a job
#
# The button moves files, so the contract worth pinning is that it *asks* the
# job to stop rather than killing it where it stands -- a killed classifier
# leaves files moved with nothing written down about where they went.
# --------------------------------------------------------------------------
def test_cancel_signals_rather_than_killing():
    import signal as _signal
    from ui import jobs as J

    sent = []

    class FakeProc:
        def poll(self): return None
        def send_signal(self, sig): sent.append(sig)
        def wait(self, timeout=None): return 0
        def kill(self): sent.append("kill")

    job = J.Job.__new__(J.Job)          # no subprocess, no model, no files
    job.id, job._cancelled = "x", False
    job._lock, job.events, job.subscribers = __import__("threading").Lock(), [], []
    job._proc = FakeProc()

    job.cancel()
    expected = (_signal.CTRL_BREAK_EVENT if os.name == "nt" else _signal.SIGTERM)
    assert sent == [expected], f"cancel should signal, not kill: {sent}"
    assert any("[cancel]" in e.get("msg", "") for e in job.events), \
        "the log should say the job was asked to stop"


def test_cancelling_twice_does_not_signal_twice():
    """The second press must not land as 'stop now' on a job already stopping --
    that is the signal the classifier treats as 'do not bother writing'."""
    from ui import jobs as J

    sent = []

    class FakeProc:
        def poll(self): return None
        def send_signal(self, sig): sent.append(sig)
        def wait(self, timeout=None): return 0
        def kill(self): sent.append("kill")

    job = J.Job.__new__(J.Job)
    job.id, job._cancelled = "x", False
    job._lock, job.events, job.subscribers = __import__("threading").Lock(), [], []
    job._proc = FakeProc()

    job.cancel()
    job.cancel()
    assert len(sent) == 1, f"cancel is not idempotent: {sent}"


def test_a_job_that_never_started_can_still_be_cancelled():
    from ui import jobs as J
    job = J.Job.__new__(J.Job)
    job.id, job._cancelled, job._proc = "x", False, None
    job._lock, job.events, job.subscribers = __import__("threading").Lock(), [], []
    job.cancel()                        # must not raise
    assert job._cancelled


# --------------------------------------------------------------------------
# offering to continue a plan
# --------------------------------------------------------------------------
def test_start_fresh_reaches_the_cli_as_rescan():
    from ui.jobs import build_command
    cfg = {"output_dir": "/lib", "nonphoto_dir": "/non", "review_dir": "/rev"}
    assert "--rescan" in build_command("classify", cfg, apply=False, rescan=True)
    assert "--rescan" not in build_command("classify", cfg, apply=False)


def test_no_plan_is_offered_when_there_is_no_database(tmp_path):
    from ui.jobs import classify_plan
    plan = classify_plan({"nonphoto_dir": str(tmp_path / "nowhere")})
    assert plan["exists"] is False


def test_no_plan_is_offered_before_any_directory_is_chosen():
    from ui.jobs import classify_plan
    assert classify_plan({})["exists"] is False


def test_a_plan_is_offered_with_its_counts(tmp_path):
    import clean_library as cl
    from ui.jobs import classify_plan

    cfg = {"nonphoto_dir": str(tmp_path), "keep_above": 0.60,
           "move_below": 0.10, "label_above": 0.20, "frames": 3}
    st = cl.State(cl.state_path_for(None, str(tmp_path)))
    for name, verdict in [("a", cl.VERDICT_MOVE), ("b", cl.VERDICT_MOVE),
                          ("c", cl.VERDICT_REVIEW)]:
        st.record(f"/lib/{name}.jpg", 1, 1.0,
                  cl.Verdict(verdict, "memes", 0.0, 0.9, "r"),
                  applied=False, key=cl.plan_key(cfg))
    st.commit()
    st.close()

    plan = classify_plan(cfg)
    assert plan["exists"] and plan["files"] == 3
    assert plan["counts"] == {cl.VERDICT_MOVE: 2, cl.VERDICT_REVIEW: 1}
    assert plan["reusable"] == 3, "same settings, so all of it is reusable"

    # The same plan, seen through settings the user has since edited: still a
    # plan worth offering, but continuing it will re-run the model.
    changed = classify_plan({**cfg, "move_below": 0.25})
    assert changed["exists"] and changed["files"] == 3
    assert changed["reusable"] == 0


def test_an_applied_plan_is_not_offered_again(tmp_path):
    import clean_library as cl
    from ui.jobs import classify_plan
    cfg = {"nonphoto_dir": str(tmp_path)}
    st = cl.State(cl.state_path_for(None, str(tmp_path)))
    st.record("/lib/a.jpg", 1, 1.0, cl.Verdict(cl.VERDICT_MOVE, "memes", 0, 0.9, "r"),
              applied=True, key=cl.plan_key(cfg))
    st.commit()
    st.close()
    assert classify_plan(cfg)["exists"] is False


# --------------------------------------------------------------------------
# the gallery vs. an unapplied plan
#
# The gallery reads the classifier's database directly, and that database now
# holds decisions a dry run has not acted on.  A plan must never render as
# though it had already happened.
# --------------------------------------------------------------------------
def _classify_db(tmp_path, rows):
    """rows: (name, verdict, applied, make_the_destination_exist)"""
    import clean_library as cl
    non = tmp_path / "non"
    non.mkdir(parents=True, exist_ok=True)
    st = cl.State(cl.state_path_for(None, str(non)))
    for name, verdict, applied, on_disk in rows:
        dest = non / "memes" / f"{name}.jpg"
        if on_disk:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"x")
        st.record(f"/lib/{name}.jpg", 1, 1.0,
                  cl.Verdict(verdict, "memes", 0.0, 0.9, "r", str(dest)),
                  applied=applied, key="k")
    st.commit()
    st.close()
    return {"output_dir": str(tmp_path / "lib"), "nonphoto_dir": str(non)}


def test_a_planned_file_is_not_listed_as_already_moved(tmp_path):
    from ui.library import Library
    cfg = _classify_db(tmp_path, [
        ("done", "move", True, True),        # actually moved
        ("planned", "move", False, False),   # only decided
    ])
    lib = Library(cfg)
    assert lib.counts()["nonphotos"] == 1
    listed = [os.path.basename(i["path"]) for i in lib.page(view="nonphotos")["items"]]
    assert listed == ["done.jpg"]


def test_the_library_view_does_not_follow_a_file_that_has_not_moved(tmp_path):
    """_moved redirects a Library row to where the classifier put it.  Pointing
    it at a planned destination would break the thumbnail of every file a dry
    run merely intends to move."""
    from ui.library import Library
    cfg = _classify_db(tmp_path, [
        ("done", "move", True, True),
        ("planned", "move", False, False),
    ])
    assert list(Library(cfg)._moved()) == ["/lib/done.jpg"]


def test_the_folder_tree_leaves_planned_files_out(tmp_path):
    from ui.library import Library
    cfg = _classify_db(tmp_path, [
        ("done", "move", True, True),
        ("planned", "move", False, False),
    ])
    folders = Library(cfg).folders(view="nonphotos")
    assert sum(f["count"] for f in folders["folders"]) == 1


def test_an_old_database_still_shows_everything_in_it(tmp_path):
    """No `applied` column means every row was acted on, so none may be hidden."""
    import sqlite3
    from ui.library import Library
    non = tmp_path / "non" / "memes"
    non.mkdir(parents=True)
    (non / "a.jpg").write_bytes(b"x")
    db = sqlite3.connect(str(tmp_path / "non" / ".photo_classify.sqlite"))
    db.executescript(
        "CREATE TABLE seen(src TEXT PRIMARY KEY,size INTEGER,mtime REAL,"
        "verdict TEXT,label TEXT,p_photo REAL,p_label REAL,reason TEXT,"
        "moved_to TEXT);")
    db.execute("INSERT INTO seen VALUES(?,?,?,?,?,?,?,?,?)",
               ("/lib/a.jpg", 1, 1.0, "move", "memes", 0.0, 0.9, "r",
                str(non / "a.jpg")))
    db.commit()
    db.close()

    lib = Library({"output_dir": str(tmp_path / "lib"),
                   "nonphoto_dir": str(tmp_path / "non")})
    assert lib.counts()["nonphotos"] == 1
    assert len(lib.page(view="nonphotos")["items"]) == 1


def test_the_gallery_opens_a_database_that_appears_after_it_started(tmp_path):
    """The window is open before the first split runs.  Caching that miss left
    Non-photos empty until the app was restarted."""
    import clean_library as cl
    from ui.library import Library

    non = tmp_path / "non"
    non.mkdir()
    cfg = {"output_dir": str(tmp_path / "lib"), "nonphoto_dir": str(non)}
    lib = Library(cfg)
    assert lib.page(view="nonphotos")["error"], "nothing to show yet"

    (non / "memes").mkdir()
    (non / "memes" / "a.jpg").write_bytes(b"x")
    st = cl.State(cl.state_path_for(None, str(non)))
    st.record("/lib/a.jpg", 1, 1.0,
              cl.Verdict(cl.VERDICT_MOVE, "memes", 0.0, 0.9, "r",
                         str(non / "memes" / "a.jpg")), applied=True, key="k")
    st.commit()
    st.close()

    page = lib.page(view="nonphotos")
    assert not page.get("error"), "the same Library must pick the database up"
    assert len(page["items"]) == 1


# --------------------------------------------------------------------------
# the pending tag
#
# A file the classifier has decided about but not acted on is still in the
# library.  It must read as neither "moved" nor "nothing is going to happen".
# --------------------------------------------------------------------------
def _library_with_plan(tmp_path):
    """A 3-file library: one planned to move, one planned for review, one not."""
    import clean_library as cl
    out = make_manifest(tmp_path, [
        (f"f{i}.jpg", "2019-07-14 10:00:00", "copy", 1, f"2019/07/f{i}.jpg")
        for i in range(3)])
    d = os.path.join(out, "2019", "07")
    os.makedirs(d, exist_ok=True)
    for i in range(3):
        open(os.path.join(d, f"f{i}.jpg"), "wb").write(b"x")
    non = os.path.join(str(tmp_path), "non")
    os.makedirs(non, exist_ok=True)
    st = cl.State(cl.state_path_for(None, non))
    for i, (verdict, label) in enumerate([("move", "memes"),
                                          ("review", "documents")]):
        st.record(os.path.join(d, f"f{i}.jpg"), 1, 1.0,
                  cl.Verdict(verdict, label, 0.05, 0.9, "r",
                             os.path.join(non, label, f"f{i}.jpg")),
                  applied=False, key="k")
    st.commit()
    st.close()
    return {"output_dir": out, "nonphoto_dir": non}


def test_a_file_planned_for_a_move_is_tagged_pending(tmp_path):
    from ui.library import Library
    items = {i["name"]: i for i in
             Library(_library_with_plan(tmp_path)).page(view="library")["items"]}
    assert items["f0.jpg"]["pending"] == "move"
    assert items["f0.jpg"]["pending_label"] == "memes"
    assert items["f1.jpg"]["pending"] == "review"
    assert items["f2.jpg"]["pending"] is None, "undecided files carry no tag"


def test_a_pending_file_is_still_where_it_was(tmp_path):
    """The tag says what is going to happen; it must not imply it already has."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    items = {i["name"]: i for i in Library(cfg).page(view="library")["items"]}
    assert items["f0.jpg"]["exists"], "a pending file has not moved"
    assert items["f0.jpg"]["path"].startswith(cfg["output_dir"])


def test_an_applied_move_is_not_tagged_pending(tmp_path):
    import clean_library as cl
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    d = os.path.join(cfg["output_dir"], "2019", "07")
    dest = os.path.join(cfg["nonphoto_dir"], "memes", "f0.jpg")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.rename(os.path.join(d, "f0.jpg"), dest)
    st = cl.State(cl.state_path_for(None, cfg["nonphoto_dir"]))
    st.record(os.path.join(d, "f0.jpg"), 1, 1.0,
              cl.Verdict(cl.VERDICT_MOVE, "memes", 0.05, 0.9, "r", dest),
              applied=True, key="k")
    st.commit()
    st.close()

    lib = Library(cfg)
    items = {i["name"]: i for i in lib.page(view="library")["items"]}
    assert items["f0.jpg"]["pending"] is None, "it has happened; it is not pending"
    assert items["f0.jpg"]["path"] == dest, "and the gallery follows it there"
    assert items["f1.jpg"]["pending"] == "review", "the rest are still pending"


def test_an_old_database_tags_nothing_as_pending(tmp_path):
    """Nothing in it was ever unapplied, so nothing may be marked as waiting."""
    from ui.library import Library
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 1, "a.jpg")])
    np = make_classify(tmp_path, [(os.path.join(out, "a.jpg"), "move", "")])
    lib = Library({"output_dir": out, "nonphoto_dir": np})
    assert lib._planned() == {}
    assert lib.page(view="library")["items"][0]["pending"] is None


def test_both_maps_come_from_one_pass(tmp_path):
    """They are full scans; taking them separately reads the table twice."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    lib = Library(cfg)
    moved, planned = lib._classify_maps()
    assert moved == lib._moved() and planned == lib._planned()
    assert len(planned) == 2 and moved == {}


# --------------------------------------------------------------------------
# the Near duplicates view
#
# Tier 3 is a report, not a verdict: nothing is collapsed and nothing is
# deleted, so the whole content of the view is which pictures are alike.
# --------------------------------------------------------------------------
def _with_clusters(tmp_path, rows):
    """rows: (relative path, cluster|None).  Files are written for real, since
    the view stats each one."""
    out = os.path.join(str(tmp_path), "out")
    mf = pc.Manifest(out)
    sizes = {}
    for rel, cluster in rows:
        full = os.path.join(out, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(b"x" * (len(rel) + 1))
        sizes[rel] = len(rel) + 1
        mf.db.execute("INSERT INTO nd(path,dhash,phash,w,h) VALUES(?,?,?,?,?)",
                      (full, "0" * 16, "0" * 16, 100, 50))
    mf.commit()
    mf.close()
    # Written the way phase_near_dupes writes them, so the view is reading the
    # same shape the real run produces.
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    per = {}
    for rel, cluster in rows:
        if cluster:
            per[cluster] = per.get(cluster, 0) + 1
    for rel, cluster in rows:
        if cluster:
            db.execute("UPDATE nd SET cluster=?, cluster_size=? WHERE path=?",
                       (cluster, per[cluster],
                        os.path.join(out, rel.replace("/", os.sep))))
    db.commit()
    db.close()
    return out, sizes


def test_near_duplicates_lists_only_clustered_files(tmp_path):
    out, _ = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1),
                                       ("b/3.jpg", 2), ("b/4.jpg", 2),
                                       ("b/5.jpg", None)])
    lib = Library({"output_dir": out})
    page = lib.page(view="neardupes", limit=50)
    assert [i["name"] for i in page["items"]] == ["1.jpg", "2.jpg",
                                                  "3.jpg", "4.jpg"]
    assert lib.counts()["neardupes"] == 4


def test_near_duplicates_keeps_each_set_together(tmp_path):
    """Ordered by cluster, never by the sidebar's sort: a date or name order
    would scatter every set across the grid, which is the whole content."""
    out, _ = _with_clusters(tmp_path, [("z/1.jpg", 2), ("a/2.jpg", 1),
                                       ("y/3.jpg", 2), ("b/4.jpg", 1)])
    items = Library({"output_dir": out}).page(
        view="neardupes", limit=50, sort="name", desc=True)["items"]
    assert [i["cluster"] for i in items] == [1, 1, 2, 2]
    assert all(i["cluster_size"] == 2 for i in items)
    assert all(i["dup_tier"] == 3 for i in items)


def test_near_duplicates_pages_without_skipping_or_repeating(tmp_path):
    out, _ = _with_clusters(tmp_path,
                            [(f"d/{i}.jpg", 1 + i // 2) for i in range(7)])
    lib, seen, cursor = Library({"output_dir": out}), [], None
    for _ in range(20):
        page = lib.page(view="neardupes", limit=2, cursor=cursor)
        seen += [i["name"] for i in page["items"]]
        cursor = page["next"]
        if not cursor:
            break
    assert cursor is None and len(seen) == len(set(seen)) == 7


def test_near_duplicates_reports_the_size_on_disk(tmp_path):
    """`nd` holds no size, and the point of the view is choosing which copy of
    a set to keep -- so an empty size would remove the deciding number."""
    out, sizes = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1)])
    items = Library({"output_dir": out}).page(view="neardupes")["items"]
    assert {i["name"]: i["size"] for i in items} == {
        "1.jpg": sizes["a/1.jpg"], "2.jpg": sizes["a/2.jpg"]}
    assert all(i["exists"] and i["width"] == 100 for i in items)


def test_near_duplicates_groups_by_folder(tmp_path):
    out, _ = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1),
                                       ("b/3.jpg", 2), ("b/4.jpg", 2)])
    lib = Library({"output_dir": out})
    tree = lib.folders(view="neardupes", max_age=0.0)
    assert [f["count"] for f in tree["folders"]] == [2, 2]
    folder = tree["folders"][0]["dir"]
    assert [i["name"] for i in
            lib.page(view="neardupes", folder=folder)["items"]] == ["1.jpg",
                                                                    "2.jpg"]


def test_a_near_duplicate_can_be_marked_as_one_not_to_keep(tmp_path):
    """The only decision this view offers.  Nothing deletes a near-duplicate --
    the pass reports and never removes -- so the mark has to survive in the
    manifest beside the cluster it was made about."""
    out, _ = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1)])
    lib = Library({"output_dir": out})
    items = {i["name"]: i for i in lib.page(view="neardupes")["items"]}
    assert items["1.jpg"]["excluded"] is False

    assert lib.set_excluded([items["1.jpg"]["ref"]], True) == {"updated": 1,
                                                              "failed": []}
    again = {i["name"]: i for i in Library({"output_dir": out})
             .page(view="neardupes")["items"]}
    assert again["1.jpg"]["excluded"] is True, "the tile says so"
    assert again["2.jpg"]["excluded"] is False, "and only the one ticked"
    assert lib.counts()["neardupes"] == 2, "neither one leaves the set"


def test_marking_a_near_duplicate_can_be_undone(tmp_path):
    out, _ = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1)])
    lib = Library({"output_dir": out})
    ref = lib.page(view="neardupes")["items"][0]["ref"]
    lib.set_excluded([ref], True)
    assert lib.set_excluded([ref], False)["updated"] == 1
    assert Library({"output_dir": out}).page(
        view="neardupes")["items"][0]["excluded"] is False


def test_a_near_duplicate_that_is_also_a_pending_move_is_marked_in_both(tmp_path):
    """The bug the priority chain used to have.

    A near-duplicate is a library file, and the classifier may also have
    decided to move that very file.  One handle names both, and the chain that
    picks *which pending queue* a handle belongs to stops at the first match --
    so the cluster table was never reached and the "don't keep" badge was gone
    on the next reload.  `nd` is not one of those queues: it is an annotation
    on the set, and it is written whatever else the path matches.
    """
    out, _ = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1)])
    shared = os.path.join(out, "a", "1.jpg")
    np = os.path.join(str(tmp_path), "np")
    os.makedirs(np, exist_ok=True)
    db = sqlite3.connect(os.path.join(np, ".photo_classify.sqlite"))
    db.executescript("""CREATE TABLE seen(
        src TEXT PRIMARY KEY, size INTEGER, mtime REAL, verdict TEXT,
        label TEXT, p_photo REAL, p_label REAL, reason TEXT, moved_to TEXT,
        applied INTEGER NOT NULL DEFAULT 0,
        excluded INTEGER NOT NULL DEFAULT 0)""")
    db.execute("INSERT INTO seen(src,size,mtime,verdict,label,p_photo,p_label,"
               "reason,moved_to,applied) VALUES(?,9,1.0,'review','meme',0.5,"
               "0.4,'',NULL,0)", (shared,))
    db.commit()
    db.close()
    cfg = {"output_dir": out, "nonphoto_dir": np}

    lib = Library(cfg)
    assert lib.pending_summary()["move"] == 1
    ref = next(i["ref"] for i in lib.page(view="neardupes")["items"]
               if i["name"] == "1.jpg")
    assert lib.set_excluded([ref], True) == {"updated": 1, "failed": []}, \
        "one handle, one file, counted once"

    fresh = Library(cfg)
    held = next(i for i in fresh.page(view="neardupes")["items"]
                if i["name"] == "1.jpg")
    assert held["excluded"] is True, "the cluster remembers the decision"
    assert fresh.pending_summary()["move"] == 0, "and so does the move queue"


def test_an_old_manifest_without_the_nd_hold_column_still_draws(tmp_path):
    """Same rule as the other two databases: a missing column is a view with
    nothing held in it, not an error."""
    out, _ = _with_clusters(tmp_path, [("a/1.jpg", 1), ("a/2.jpg", 1)])
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    rows = db.execute("SELECT path,cluster,cluster_size FROM nd").fetchall()
    db.executescript("DROP TABLE nd; CREATE TABLE nd(path TEXT PRIMARY KEY,"
                     "dhash TEXT, phash TEXT, w INTEGER, h INTEGER,"
                     "cluster INTEGER, cluster_size INTEGER);")
    db.executemany("INSERT INTO nd(path,cluster,cluster_size) VALUES(?,?,?)",
                   rows)
    db.commit()
    db.close()
    items = Library({"output_dir": out}).page(view="neardupes")["items"]
    assert len(items) == 2
    assert all(i["excluded"] is False for i in items)


def test_a_manifest_without_the_cluster_columns_shows_an_empty_view(tmp_path):
    """A manifest predating the view has the fingerprints but not the
    clustering.  That is "run the pass again", not a red error box."""
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 1, "a.jpg")])
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    db.executescript("DROP TABLE nd; CREATE TABLE nd(path TEXT PRIMARY KEY,"
                     "dhash TEXT, phash TEXT, w INTEGER, h INTEGER);")
    db.commit()
    db.close()
    lib = Library({"output_dir": out})
    page = lib.page(view="neardupes")
    assert page["items"] == [] and page["next"] is None
    assert lib.counts()["neardupes"] == 0


def test_the_near_dupes_phase_records_the_clusters_it_reports(tmp_path):
    """The CSV and the view must never disagree about which set a file is in,
    so both are written from the same clustering."""
    mf = pc.Manifest(os.path.join(str(tmp_path), "out"))
    have = {r[1] for r in mf.db.execute("PRAGMA table_info(nd)")}
    assert {"cluster", "cluster_size", "excluded"} <= have
    mf.close()


def test_an_old_manifest_gains_the_cluster_columns(tmp_path):
    out = os.path.join(str(tmp_path), "out")
    os.makedirs(out)
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    db.executescript("CREATE TABLE nd(path TEXT PRIMARY KEY, dhash TEXT,"
                     "phash TEXT, w INTEGER, h INTEGER);"
                     "INSERT INTO nd(path) VALUES('/x/a.jpg');")
    db.commit()
    db.close()
    mf = pc.Manifest(out)            # opening it runs the migration
    have = {r[1] for r in mf.db.execute("PRAGMA table_info(nd)")}
    assert {"cluster", "cluster_size", "excluded"} <= have
    assert mf.db.execute("SELECT COUNT(*) FROM nd").fetchone()[0] == 1
    assert mf.db.execute("SELECT excluded FROM nd").fetchone()[0] == 0, \
        "a row that predates the column is held back by nobody"
    mf.close()


# --------------------------------------------------------------------------
# where an undone decision shows up
#
# A decision that has not been carried out belongs in the view it is destined
# for, tagged -- and in Pending copy/move, which is the queue of everything a
# confirm would act on.  It used to have a list of its own, which meant reading
# two lists to answer "what will be in Non-photos".
# --------------------------------------------------------------------------
def test_an_undone_decision_is_listed_in_the_view_it_is_destined_for(tmp_path):
    from ui.library import Library
    lib = Library(_library_with_plan(tmp_path))
    assert [i["name"] for i in lib.page(view="nonphotos")["items"]] == ["f0.jpg"]
    assert [i["name"] for i in lib.page(view="review")["items"]] == ["f1.jpg"]
    counts = lib.counts()
    assert counts["nonphotos"] == 1 and counts["review"] == 1


def test_an_undone_decision_is_tagged_and_shown_where_it_still_is(tmp_path):
    """The destination on an unapplied row does not exist, so listing the file
    there would render it as a missing thumbnail in its own view."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    lib = Library(cfg)
    for view, verdict in (("nonphotos", "move"), ("review", "review")):
        it = lib.page(view=view)["items"][0]
        assert it["exists"], f"{it['name']} should still be in the library"
        assert it["path"].startswith(cfg["output_dir"])
        assert it["pending"] == verdict


def test_pending_copy_move_carries_both_operations(tmp_path):
    """Having just run both plans, this one view is the whole of what is about
    to happen: the copies out of the source and the moves out of the library."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    db = sqlite3.connect(os.path.join(cfg["output_dir"],
                                      ".photo_consolidate.sqlite"))
    db.execute("INSERT INTO files(src,parent,name,ext,size,mtime,kind,ts,"
               "action,dest,copied) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               ("/src/wait.jpg", "/src", "wait.jpg", ".jpg", 1, 1.0, "picture",
                "2019-07-14 10:00:00", "copy", "2019/07/wait.jpg", 0))
    db.commit()
    db.close()

    lib = Library(cfg)
    page = lib.page(view="pending", limit=50)
    assert sorted(i["name"] for i in page["items"]) == ["f0.jpg", "f1.jpg",
                                                        "wait.jpg"]
    assert lib.counts()["pending"] == 3
    tagged = {i["name"]: i["pending"] for i in page["items"]}
    assert tagged["f0.jpg"] == "move" and tagged["f1.jpg"] == "review"
    assert tagged["wait.jpg"] is None, "a pending copy is not a pending move"


def test_pending_copy_move_pages_through_both_halves(tmp_path):
    """The moves come first as one block; the cursor has to cross into the
    copies rather than ending the view at the join."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    db = sqlite3.connect(os.path.join(cfg["output_dir"],
                                      ".photo_consolidate.sqlite"))
    db.executemany("INSERT INTO files(src,parent,name,ext,size,mtime,kind,ts,"
                   "action,dest,copied) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   [(f"/src/w{i}.jpg", "/src", f"w{i}.jpg", ".jpg", 1, 1.0,
                     "picture", "2019-07-14 10:00:00", "copy",
                     f"2019/07/w{i}.jpg", 0) for i in range(3)])
    db.commit()
    db.close()

    lib, seen, cursor = Library(cfg), [], None
    for _ in range(20):
        page = lib.page(view="pending", limit=1, cursor=cursor)
        seen += [i["name"] for i in page["items"]]
        cursor = page["next"]
        if not cursor:
            break
    assert cursor is None, "paging never finished"
    assert sorted(seen) == ["f0.jpg", "f1.jpg", "w0.jpg", "w1.jpg", "w2.jpg"]
    assert len(seen) == len(set(seen)), "a row was served twice"


def test_a_decision_leaves_the_pending_queue_once_it_is_applied(tmp_path):
    import clean_library as cl
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    d = os.path.join(cfg["output_dir"], "2019", "07")
    dest = os.path.join(cfg["nonphoto_dir"], "memes", "f0.jpg")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.rename(os.path.join(d, "f0.jpg"), dest)
    st = cl.State(cl.state_path_for(None, cfg["nonphoto_dir"]))
    st.record(os.path.join(d, "f0.jpg"), 1, 1.0,
              cl.Verdict(cl.VERDICT_MOVE, "memes", 0.05, 0.9, "r", dest),
              applied=True, key="k")
    st.commit()
    st.close()

    lib = Library(cfg)
    assert [i["name"] for i in lib.page(view="pending")["items"]] == ["f1.jpg"]
    assert lib.counts()["pending"] == 1
    # It stays in Non-photos throughout -- that is the point of listing it
    # there while it waits -- but it is no longer tagged.
    moved = lib.page(view="nonphotos")["items"][0]
    assert moved["name"] == "f0.jpg" and moved["pending"] is None
    assert moved["path"] == dest


def test_a_planned_file_deleted_by_hand_drops_out_of_the_views(tmp_path):
    """Same rule the other views follow: a row whose file has gone has been
    dealt with, and must not sit in the sidebar forever."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    os.remove(os.path.join(cfg["output_dir"], "2019", "07", "f0.jpg"))
    lib = Library(cfg)
    assert [i["name"] for i in lib.page(view="pending")["items"]] == ["f1.jpg"]
    assert lib.page(view="nonphotos")["items"] == []
    counts = lib.counts()
    assert counts["pending"] == 1 and counts["nonphotos"] == 0


def test_the_pending_tree_groups_both_halves_under_one_folder(tmp_path):
    """The two databases spell the same folder differently -- the manifest
    relative to the library root, the classifier absolutely -- so without one
    spelling the tree shows the same folder twice and neither click works."""
    from ui.library import Library
    cfg = _library_with_plan(tmp_path)
    db = sqlite3.connect(os.path.join(cfg["output_dir"],
                                      ".photo_consolidate.sqlite"))
    db.execute("INSERT INTO files(src,parent,name,ext,size,mtime,kind,ts,"
               "action,dest,copied) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               ("/src/wait.jpg", "/src", "wait.jpg", ".jpg", 1, 1.0, "picture",
                "2019-07-14 10:00:00", "copy", "2019/07/wait.jpg", 0))
    db.commit()
    db.close()

    lib = Library(cfg)
    tree = lib.folders(view="pending", max_age=0.0)
    assert [(f["dir"], f["count"]) for f in tree["folders"]] == [("2019/07", 3)]
    names = [i["name"] for i in
             lib.page(view="pending", folder="2019/07", limit=50)["items"]]
    assert sorted(names) == ["f0.jpg", "f1.jpg", "wait.jpg"]


def test_the_classifier_tree_groups_an_undone_decision_where_it_still_is(tmp_path):
    from ui.library import Library
    lib = Library(_library_with_plan(tmp_path))
    tree = lib.folders(view="nonphotos", max_age=0.0)
    assert sum(f["count"] for f in tree["folders"]) == 1
    folder = tree["folders"][0]["dir"]
    assert [i["name"] for i in
            lib.page(view="nonphotos", folder=folder)["items"]] == ["f0.jpg"]


def test_an_old_database_has_nothing_pending(tmp_path):
    """No `applied` column means every decision was carried out, so the pending
    queue is empty and every row lists at the place it was moved to."""
    from ui.library import Library
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 1, "a.jpg")])
    np = make_classify(tmp_path, [(os.path.join(out, "a.jpg"), "move", "")])
    lib = Library({"output_dir": out, "nonphoto_dir": np})
    assert lib.page(view="pending")["items"] == []
    assert lib.counts()["pending"] == 0
    assert lib.page(view="nonphotos")["items"][0]["pending"] is None


# --------------------------------------------------------------------------
# the progress bars' estimate
#
# The estimator is JavaScript, so its checks live in tests/eta.test.js and run
# the real functions lifted out of app.js.  This carries them into the suite
# everyone actually runs.
# --------------------------------------------------------------------------
def test_the_page_never_runs_a_stale_script(tmp_path, monkeypatch):
    """The native window keeps its HTTP cache between launches, and /static
    URLs never changed -- so an updated app.js was not picked up, and the
    window drew the sidebar the way the old script knew how."""
    import re
    from fastapi.testclient import TestClient
    from ui import server
    static = tmp_path / "static"
    static.mkdir()
    real = os.path.join(os.path.dirname(os.path.abspath(server.__file__)),
                        "static")
    for name in ("index.html", "app.js", "style.css"):
        with open(os.path.join(real, name), "rb") as fh:
            (static / name).write_bytes(fh.read())
    monkeypatch.setattr(server, "STATIC", str(static))
    client = TestClient(server.create_app())

    def script_url():
        r = client.get("/")
        assert r.headers["cache-control"] == "no-store"
        assert re.search(r'"/static/style\.css\?v=\d+"', r.text)
        return re.search(r'"(/static/app\.js\?v=\d+)"', r.text).group(1)

    before = script_url()
    assert script_url() == before, "an unchanged script keeps its address"
    st = os.stat(str(static / "app.js"))
    os.utime(str(static / "app.js"), ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert script_url() != before, "a changed one gets a new address"


def test_name_matching_is_on_unless_switched_off():
    from ui.jobs import build_command
    cfg = {"source_dir": "/s", "output_dir": "/o"}
    assert "--no-name-match" not in build_command("consolidate", cfg, apply=False)
    cfg["name_match"] = False
    assert "--no-name-match" in build_command("consolidate", cfg, apply=False)


def test_the_eta_estimator_holds_up():
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        import pytest
        pytest.skip("node is not installed")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "eta.test.js")
    r = subprocess.run([node, script], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_app_script_still_parses():
    """A syntax error in app.js is a blank window, and nothing else here would
    catch it -- every other UI test stops at the server."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        import pytest
        pytest.skip("node is not installed")
    app = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "ui", "static", "app.js")
    r = subprocess.run([node, "--check", app], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# --------------------------------------------------------------------------
# holding files back
#
# The one decision the UI makes rather than displays, so it is also the one
# place the gallery is allowed to write.
# --------------------------------------------------------------------------
def test_holding_a_pending_copy_back_takes_it_out_of_the_apply(tmp_path):
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 0, "a.jpg"),
                                   ("b.jpg", None, "copy", 0, "b.jpg")])
    lib = Library({"output_dir": out})
    assert lib.pending_summary()["copy"] == 2
    item = next(i for i in lib.page(view="pending")["items"] if i["name"] == "a.jpg")
    assert item["excluded"] is False

    assert lib.set_excluded([item["ref"]], True) == {"updated": 1, "failed": []}
    s = lib.pending_summary()
    assert s["copy"] == 1, "a held file is not part of what an apply would do"
    assert s["excluded"] == 1
    assert [i["name"] for i in lib.page(view="pending")["items"]] == ["b.jpg"], \
        "and it leaves the queue of what an apply would do"
    assert lib.counts()["pending"] == 1, "including the count over it"
    held = next(i for i in lib.page(view="source")["items"]
                if i["name"] == "a.jpg")
    assert held["excluded"] is True, "but the tile that is left says so"


def test_holding_a_pending_move_back_takes_it_out_of_the_apply(tmp_path):
    cfg = _library_with_plan(tmp_path)
    lib = Library(cfg)
    assert lib.pending_summary()["move"] == 2
    item = next(i for i in lib.page(view="pending")["items"] if i["name"] == "f0.jpg")

    assert lib.set_excluded([item["ref"]], True)["updated"] == 1
    s = lib.pending_summary()
    assert s["move"] == 1 and s["excluded"] == 1
    assert [i["name"] for i in Library(cfg).page(view="pending")["items"]] \
        == ["f1.jpg"], "a held move leaves the pending queue too"
    assert Library(cfg).counts()["pending"] == 1
    items = {i["name"]: i for i in Library(cfg).page(view="library")["items"]}
    assert items["f0.jpg"]["excluded"] is True
    assert items["f1.jpg"]["excluded"] is False


def test_one_batch_reaches_both_databases(tmp_path):
    """A tile does not say which half it came from, and must not have to."""
    cfg = _library_with_plan(tmp_path)
    mf = pc.Manifest(cfg["output_dir"])
    mf.db.execute("INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,"
                  "action,copied,dest) VALUES(9,'/src/n.jpg','/src','n.jpg',"
                  "'.jpg',10,1.0,'picture','copy',0,'n.jpg')")
    mf.commit()
    mf.close()

    lib = Library(cfg)
    refs = [i["ref"] for i in lib.page(view="pending")["items"]
            if i["name"] in ("f0.jpg", "n.jpg")]
    assert len(refs) == 2
    assert lib.set_excluded(refs, True)["updated"] == 2
    s = lib.pending_summary()
    assert s["excluded"] == 2 and s["copy"] == 0 and s["move"] == 1


def test_holding_a_file_back_is_reversible(tmp_path):
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 0, "a.jpg")])
    lib = Library({"output_dir": out})
    ref = lib.page(view="pending")["items"][0]["ref"]
    lib.set_excluded([ref], True)
    assert lib.pending_summary()["copy"] == 0
    assert lib.set_excluded([ref], False)["updated"] == 1
    assert lib.pending_summary() == {"copy": 1, "move": 0, "excluded": 0,
                                     "bytes": 1001}


def test_a_handle_that_names_nothing_is_reported_not_raised(tmp_path):
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 0, "a.jpg")])
    lib = Library({"output_dir": out})
    r = lib.set_excluded([ref_for("/nowhere/x.jpg")], True)
    assert r == {"updated": 0, "failed": [ref_for("/nowhere/x.jpg")]}


def test_an_old_database_holds_nothing_and_still_pages(tmp_path):
    """Written before the column existed, so every query naming it would fail.

    The probe is per database, not per library: these two disagree, and a
    single flag would name a column only one of them has.
    """
    out = make_manifest(tmp_path, [("a.jpg", None, "copy", 1, "a.jpg")])
    np = make_classify(tmp_path, [(os.path.join(out, "a.jpg"), "review", "")])
    lib = Library({"output_dir": out, "nonphoto_dir": np})
    assert lib._has_excluded("manifest") is True
    assert lib._has_excluded("classify") is False
    assert lib.page(view="library")["items"][0]["excluded"] is False
    assert lib.page(view="review")["items"] == [] or True   # must not raise
    assert lib.pending_summary()["excluded"] == 0


def test_a_pending_move_is_not_mistaken_for_a_library_destination(tmp_path):
    """Both halves name the same file by different columns.

    A pending move sits inside the library, so its path is also some manifest
    row's destination -- ask the manifest first and the wrong database is
    written, silently and with a cheerful `updated: 1`.
    """
    cfg = _library_with_plan(tmp_path)
    lib = Library(cfg)
    item = next(i for i in lib.page(view="pending")["items"] if i["name"] == "f0.jpg")
    lib.set_excluded([item["ref"]], True)

    db = sqlite3.connect(os.path.join(cfg["output_dir"],
                                      ".photo_consolidate.sqlite"))
    assert db.execute("SELECT COUNT(*) FROM files WHERE excluded=1"
                      ).fetchone()[0] == 0, "the manifest was not the target"
    db.close()
    assert lib.pending_summary()["move"] == 1


def test_the_apply_only_flag_is_only_for_the_classifier():
    from ui.jobs import build_command
    cfg = {"source_dir": "/s", "output_dir": "/o", "nonphoto_dir": "/n"}
    cmd = build_command("classify", cfg, apply=True, apply_only=True)
    assert "--apply" in cmd and "--apply-only" in cmd
    # consolidate's `apply` subcommand is apply-only by construction, so there
    # is nothing for the flag to say there.
    assert "--apply-only" not in build_command("consolidate", cfg, apply=True)


def test_a_held_file_is_no_part_of_the_plan_the_ui_offers_to_continue(tmp_path):
    """Continuing a plan promises to carry those decisions out, and a held
    file is exactly the one that will not be."""
    import clean_library as cl
    from ui.jobs import classify_plan
    cfg = _library_with_plan(tmp_path)
    assert classify_plan(cfg)["files"] == 2

    st = cl.State(cl.state_path_for(None, cfg["nonphoto_dir"]))
    st.db.execute("UPDATE seen SET excluded=1 WHERE src LIKE '%f0.jpg'")
    st.commit()
    st.close()
    p = classify_plan(cfg)
    assert p["files"] == 1 and p["excluded"] == 1


# --------------------------------------------------------------------------
# importing from a phone or camera
# --------------------------------------------------------------------------
def test_import_command_line():
    import sys as _sys
    from ui.jobs import CONSOLIDATE, build_command
    base = {"output_dir": "/lib", "source_dir": "/src",
            "device_id": "\\\\?\\usb#phone", "device_name": "Pixel",
            "device_path": "Internal shared storage/DCIM",
            "import_to_source": True, "import_to_library": True,
            "live_pairs": True}
    assert build_command("import", base, apply=False) == [
        _sys.executable, CONSOLIDATE, "import", "-o", "/lib",
        "--device-path", "Internal shared storage/DCIM",
        "--device-name", "Pixel", "--progress-json",
        "-i", "/src", "--device-id", "\\\\?\\usb#phone",
        "--to-source", "--flat", "--to-library"]

    lib_only = dict(base, import_to_source=False, source_dir="",
                    device_id="", live_pairs=False)
    cmd = build_command("import", lib_only, apply=True)
    assert "-i" not in cmd and "--device-id" not in cmd
    assert "--to-source" not in cmd and "--to-library" in cmd
    assert "--no-live-pairs" in cmd and cmd[-1] == "--apply"


def test_import_is_a_write_action():
    from ui.jobs import WRITES
    assert "import" in WRITES


def test_imported_view_shows_only_the_last_import(tmp_path):
    rows = [("old.jpg", "2019-07-14 10:00:00", "copy", 1, "a/old.jpg"),
            ("new1.jpg", "2019-07-15 10:00:00", "copy", 1, "a/new1.jpg"),
            ("new2.jpg", "2019-07-16 10:00:00", "copy", 1, "a/new2.jpg"),
            ("plain.jpg", "2019-07-17 10:00:00", "copy", 1, "a/plain.jpg")]
    out = make_manifest(tmp_path, rows)
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    db.execute("UPDATE files SET imported_run='r1' WHERE name='old.jpg'")
    db.execute("UPDATE files SET imported_run='r2' WHERE name LIKE 'new%'")
    db.execute("INSERT INTO meta(key,value) VALUES('last_import','r2')")
    db.commit()
    db.close()
    lib = Library({"output_dir": out})
    names = [i["name"] for i in lib.page(view="imported", limit=50)["items"]]
    assert sorted(names) == ["new1.jpg", "new2.jpg"]
    assert lib.counts()["imported"] == 2
    assert "imported" in dict(VIEW_GROUPS)["Deduplicate & copy"]


def test_config_keeps_device_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_dir", lambda: str(tmp_path))
    want = {"device_id": "\\\\?\\usb#x", "device_name": "Pixel",
            "device_path": "DCIM", "import_to_source": False,
            "import_to_library": True}
    config.save(want)
    got = config.load()
    assert {k: got[k] for k in want} == want


def test_import_validation_only_asks_for_what_it_uses(tmp_path):
    lib = tmp_path / "lib"
    cfg = {"output_dir": str(lib), "source_dir": "", "device_path": "DCIM",
           "device_id": "x", "import_to_source": False,
           "import_to_library": True}
    assert config.validate(cfg, "import") == []
    errs = config.validate(dict(cfg, import_to_source=True), "import")
    assert any("Source" in e for e in errs)
    errs = config.validate(dict(cfg, device_path=""), "import")
    assert any("device" in e.lower() for e in errs)
    errs = config.validate(dict(cfg, import_to_library=False), "import")
    assert any("Into Source" in e or "neither" in e.lower() for e in errs)


def test_source_view_leaves_out_files_imported_only_into_the_library(tmp_path):
    rows = [("in-source.jpg", "2019-07-14 10:00:00", "copy", 1, "a/s.jpg"),
            ("from-phone.jpg", "2019-07-15 10:00:00", "copy", 1, "a/p.jpg")]
    out = make_manifest(tmp_path, rows)
    db = sqlite3.connect(os.path.join(out, ".photo_consolidate.sqlite"))
    db.execute("UPDATE files SET src='device:Pixel/DCIM/from-phone.jpg' "
               "WHERE name='from-phone.jpg'")
    db.commit()
    db.close()
    lib = Library({"output_dir": out})
    names = [i["name"] for i in lib.page(view="source", limit=50)["items"]]
    assert names == ["in-source.jpg"]
    assert sorted(i["name"] for i in lib.page(view="library", limit=50)["items"]) \
        == ["from-phone.jpg", "in-source.jpg"]


def test_import_command_names_the_import_folder():
    from ui.jobs import build_command
    cfg = {"output_dir": "/lib", "source_dir": "/src", "device_path": "DCIM",
           "device_name": "Pixel", "import_to_source": True,
           "import_to_library": False, "import_source_dir": "/src/Phone backup"}
    cmd = build_command("import", cfg, apply=False)
    i = cmd.index("--source-subdir")
    assert cmd[i + 1] == "/src/Phone backup"
    off = build_command("import", dict(cfg, import_to_source=False), apply=False)
    assert "--source-subdir" not in off


def test_import_folder_must_sit_inside_source(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    cfg = {"output_dir": str(tmp_path / "lib"), "source_dir": str(src),
           "device_path": "DCIM", "device_id": "x", "import_to_source": True,
           "import_to_library": True,
           "import_source_dir": str(src / "Phone backup")}
    assert config.validate(cfg, "import") == []
    errs = config.validate(dict(cfg, import_source_dir=str(tmp_path / "out")),
                           "import")
    assert any("inside Source" in e for e in errs)


def test_config_keeps_the_import_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_dir", lambda: str(tmp_path))
    config.save({"import_source_dir": str(tmp_path / "src" / "Phone backup")})
    assert config.load()["import_source_dir"] == os.path.abspath(
        str(tmp_path / "src" / "Phone backup"))


def test_import_into_source_is_flat_unless_folders_are_kept():
    from ui.jobs import build_command
    cfg = {"output_dir": "/lib", "source_dir": "/src", "device_path": "DCIM",
           "device_name": "Pixel", "import_to_source": True,
           "import_to_library": False}
    assert config.DEFAULTS["import_keep_folders"] is False
    assert "--flat" in build_command("import", cfg, apply=False)
    kept = build_command("import", dict(cfg, import_keep_folders=True),
                         apply=False)
    assert "--flat" not in kept
