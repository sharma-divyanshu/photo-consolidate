"""Importing from a phone, camera or SD card.

Every test drives a folder-backed device, so none of them needs a phone.  The
Windows Portable Devices backend implements the same interface and is checked
by hand against a real device.

    python -m pytest tests/test_import.py -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import device_source as ds  # noqa: E402

import pytest  # noqa: E402


def _write(path, data=b"x"):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), "wb") as fh:
        fh.write(data)
    return str(path)


# --------------------------------------------------------------------------
# Task 1: the device interface
# --------------------------------------------------------------------------
def test_folder_device_walks_every_file_with_posix_rel_paths(tmp_path):
    root = tmp_path / "card"
    a = _write(root / "DCIM" / "100APPLE" / "IMG_1.JPG", b"a" * 10)
    b = _write(root / "DCIM" / "a.mp4", b"b" * 25)
    dev = ds.FolderDevice(str(root), "Cam")
    got = {f.rel_path: f for f in dev.walk()}
    assert set(got) == {"DCIM/100APPLE/IMG_1.JPG", "DCIM/a.mp4"}
    assert got["DCIM/100APPLE/IMG_1.JPG"].size == os.path.getsize(a)
    assert got["DCIM/a.mp4"].size == os.path.getsize(b)
    for rel, f in got.items():
        assert f.persistent_id == rel
        assert f.mtime == pytest.approx(os.path.getmtime(f.object_id))
    with dev.open(got["DCIM/a.mp4"]) as fh:
        assert fh.read() == b"b" * 25
    assert dev.name == "Cam"


def test_folder_device_does_not_follow_symlinks(tmp_path):
    root = tmp_path / "card"
    _write(root / "DCIM" / "IMG_1.JPG")
    outside = tmp_path / "elsewhere"
    _write(outside / "secret.jpg")
    try:
        os.symlink(str(outside), str(root / "link"), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    rels = {f.rel_path for f in ds.FolderDevice(str(root), "Cam").walk()}
    assert rels == {"DCIM/IMG_1.JPG"}


def test_open_device_with_no_id_is_a_folder(tmp_path):
    dev = ds.open_device("", str(tmp_path), "Cam")
    assert isinstance(dev, ds.FolderDevice)
    assert dev.name == "Cam"


# --------------------------------------------------------------------------
# Task 2: ledger, command line and the dry-run plan
# --------------------------------------------------------------------------
import sqlite3  # noqa: E402

import photo_consolidate as pc  # noqa: E402
import device_import as di  # noqa: E402


def _exit_code(argv):
    try:
        return pc.main(argv)
    except SystemExit as e:
        return e.code


def _import_argv(card, out, *extra, src=None, name="Phone"):
    argv = ["import", "-o", str(out), "--device-path", str(card),
            "--device-name", name]
    if src is not None:
        argv += ["-i", str(src)]
    return argv + list(extra)


def _tree(root):
    out = set()
    for dp, _dn, fns in os.walk(str(root)):
        for fn in fns:
            out.add(os.path.relpath(os.path.join(dp, fn), str(root))
                    .replace(os.sep, "/"))
    return out


def test_import_dry_run_reports_counts_and_writes_nothing(tmp_path, capsys):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    for n in ("a", "b", "c"):
        _write(card / "DCIM" / f"{n}.jpg", n.encode() * 50)
    _write(card / "DCIM" / "notes.txt", b"hello")
    os.makedirs(str(src))
    code = _exit_code(_import_argv(card, out, "--to-source", "--to-library",
                                   src=src))
    assert code == 0
    assert "3 to transfer" in capsys.readouterr().out
    assert _tree(src) == set()
    assert {p for p in _tree(out) if not p.startswith(".photo_consolidate")} \
        == set()


def test_import_requires_a_target(tmp_path):
    card = tmp_path / "card"
    _write(card / "a.jpg")
    assert _exit_code(_import_argv(card, tmp_path / "out")) == 2


def test_import_to_source_requires_an_existing_source(tmp_path, capsys):
    card = tmp_path / "card"
    _write(card / "a.jpg")
    assert _exit_code(_import_argv(card, tmp_path / "out", "--to-source")) == 2
    assert "Source" in capsys.readouterr().out
    assert _exit_code(_import_argv(card, tmp_path / "out", "--to-source",
                                   src=tmp_path / "nope")) == 2


def test_import_creates_a_library_if_there_is_none(tmp_path):
    card, out = tmp_path / "card", tmp_path / "fresh"
    _write(card / "a.jpg")
    assert _exit_code(_import_argv(card, out, "--to-library")) == 0
    assert os.path.isfile(str(out / pc.MANIFEST_NAME))


def test_ledger_hit_needs_same_size_and_mtime(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    a = _write(card / "a.jpg", b"a" * 40)
    _write(card / "b.jpg", b"b" * 40)
    dev = ds.FolderDevice(str(card), "Phone")
    mf = pc.Manifest(str(out))
    st = os.stat(a)
    mf.db.execute("INSERT INTO imported(device,persistent_id,rel_path,size,"
                  "mtime,outcome,at) VALUES('Phone','a.jpg','a.jpg',?,?,"
                  "'known','now')", (st.st_size, st.st_mtime))
    opts = di.ImportOptions(device_name="Phone", to_source=False,
                            to_library=True, source_root=None,
                            output_root=str(out))
    plan = di.plan_import(mf, dev, opts)
    assert (plan.on_device, plan.already_checked) == (2, 1)
    assert [f.rel_path for f in plan.to_check] == ["b.jpg"]
    assert plan.bytes_to_check == 40

    os.utime(a, (st.st_atime, st.st_mtime + 60))
    plan = di.plan_import(mf, dev, opts)
    mf.close()
    assert sorted(f.rel_path for f in plan.to_check) == ["a.jpg", "b.jpg"]


def test_migrate_adds_imported_run_to_an_old_manifest(tmp_path):
    out = tmp_path / "out"
    os.makedirs(str(out))
    db = sqlite3.connect(str(out / pc.MANIFEST_NAME))
    db.execute("CREATE TABLE files(id INTEGER PRIMARY KEY, src TEXT UNIQUE "
               "NOT NULL, parent TEXT NOT NULL, name TEXT NOT NULL, ext TEXT "
               "NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, kind TEXT "
               "NOT NULL, meta_done INTEGER NOT NULL DEFAULT 0, ts TEXT, "
               "ts_source TEXT, ts_note TEXT, width INTEGER, height INTEGER, "
               "exif_count INTEGER NOT NULL DEFAULT 0, duration REAL, partial "
               "TEXT, sha256 TEXT, payload TEXT, pkey TEXT, action TEXT, dup_of "
               "INTEGER, dup_tier INTEGER, dest TEXT, pair_of INTEGER, copied "
               "INTEGER NOT NULL DEFAULT 0, verified INTEGER NOT NULL DEFAULT 0)")
    db.commit()
    db.close()
    mf = pc.Manifest(str(out))
    cols = {r[1] for r in mf.db.execute("PRAGMA table_info(files)")}
    idx = {r[1] for r in mf.db.execute("PRAGMA index_list(files)")}
    mf.close()
    assert "imported_run" in cols
    assert "ix_files_imported" in idx


# --------------------------------------------------------------------------
# Task 3: transfer, and "does the library already have it?"
# --------------------------------------------------------------------------
from test_dedup import make_jpeg  # noqa: E402


class CountingDevice(ds.FolderDevice):
    def __init__(self, root, name, prefix=""):
        super().__init__(root, name)
        self.opens = 0
        self.prefix = prefix

    def walk(self):
        for f in super().walk():
            yield ds.DeviceFile(f.object_id, self.prefix + f.persistent_id,
                                f.rel_path, f.size, f.mtime)

    def open(self, f):
        self.opens += 1
        return super().open(f)


class _Broken:
    def __init__(self, fh, after):
        self.fh, self.left = fh, after

    def read(self, n=-1):
        if self.left <= 0:
            raise OSError("device disconnected")
        b = self.fh.read(min(n if n > 0 else self.left, self.left))
        self.left -= len(b)
        return b

    def close(self):
        self.fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FlakyDevice(ds.FolderDevice):
    def __init__(self, root, name, bad):
        super().__init__(root, name)
        self.bad = bad

    def open(self, f):
        fh = super().open(f)
        return _Broken(fh, 10) if f.rel_path == self.bad else fh


def _opts(out, src=None, name="Phone", to_library=True):
    return di.ImportOptions(device_name=name, to_source=src is not None,
                            to_library=to_library,
                            source_root=str(src) if src else None,
                            output_root=str(out))


def _apply(dev, out, src=None, to_library=True):
    mf = pc.Manifest(str(out))
    try:
        opts = _opts(out, src, dev.name, to_library)
        plan = di.plan_import(mf, dev, opts)
        res = di.run_import(mf, dev, opts, plan, "run1")
        mf.commit()
        return res
    finally:
        mf.close()


def _planned_library(tmp_path, files):
    """A Source holding `files` ({rel: bytes}), planned (not applied) into out."""
    src, out = tmp_path / "src", tmp_path / "out"
    for rel, data in files.items():
        _write(src / rel, data)
    # junk test bytes log decode errors (exit 1); only a usage error matters
    assert pc.main(["run", "-i", str(src), "-o", str(out)]) in (0, 1)
    return src, out


def test_known_by_bytes_even_when_the_library_never_hashed_it(tmp_path):
    data = b"unique-size-photo" * 37
    src, out = _planned_library(tmp_path, {"old/p.jpg": data})
    mf = pc.Manifest(str(out))
    assert mf.db.execute("SELECT sha256 FROM files").fetchone()[0] is None
    mf.close()
    _write(tmp_path / "card" / "DCIM" / "IMG_7.JPG", data)
    res = _apply(ds.FolderDevice(str(tmp_path / "card"), "Phone"), out)
    assert (res["known"], res["new"]) == (1, 0)


def test_known_by_payload_after_exif_strip(tmp_path):
    src, out = _planned_library(tmp_path, {"old/p.jpg": make_jpeg()})
    other = make_jpeg(app0=b"JFIF\x00\x01\x02\x00\x00\x48\x00\x48\x00\x00XX")
    assert other != make_jpeg()
    _write(tmp_path / "card" / "IMG_1.JPG", other)
    res = _apply(ds.FolderDevice(str(tmp_path / "card"), "Phone"), out)
    assert (res["known"], res["new"]) == (1, 0)


def test_second_import_transfers_nothing(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    for n in "abc":
        _write(card / f"{n}.jpg", n.encode() * 30)
    dev = CountingDevice(str(card), "Phone")
    _apply(dev, out)
    assert dev.opens == 3
    dev.opens = 0
    _apply(dev, out)
    assert dev.opens == 0


def test_reset_phone_is_still_recognized(tmp_path):
    data = b"q" * 77
    src, out = _planned_library(tmp_path, {"old/q.jpg": data})
    _write(tmp_path / "card" / "q.jpg", data)
    _apply(CountingDevice(str(tmp_path / "card"), "Phone"), out)
    reset = CountingDevice(str(tmp_path / "card"), "Phone", prefix="new-")
    res = _apply(reset, out)
    assert reset.opens == 1
    assert res["known"] == 1


def test_leftovers_from_a_killed_run_are_cleared(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "a.jpg", b"a" * 20)
    stray = _write(out / ".import_tmp" / "x.part", b"half a photo")
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert not os.path.exists(stray)
    assert os.listdir(str(out / ".import_tmp")) == []


def test_failed_stream_leaves_no_file_and_no_ledger_row(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    for n in "abc":
        _write(card / f"{n}.jpg", n.encode() * 30)
    res = _apply(FlakyDevice(str(card), "Phone", bad="b.jpg"), out)
    assert res["errors"] == 1
    assert res["new"] + res["known"] == 2
    assert os.listdir(str(out / ".import_tmp")) == []
    mf = pc.Manifest(str(out))
    ledger = {r[0] for r in mf.db.execute("SELECT rel_path FROM imported")}
    errs = mf.db.execute("SELECT phase, path FROM errors "
                         "WHERE phase='import'").fetchall()
    mf.close()
    assert ledger == {"a.jpg", "c.jpg"}
    assert [tuple(e) for e in errs] == [("import", "b.jpg")]


# --------------------------------------------------------------------------
# Task 4: placing new files into Source and the library
# --------------------------------------------------------------------------
import struct  # noqa: E402
from datetime import datetime as _dt  # noqa: E402


def _box(tag, body):
    return struct.pack(">I", len(body) + 8) + tag + body


def _mp4(created: _dt, seconds: float):
    ct = int((created - _dt(1904, 1, 1)).total_seconds())
    mvhd = b"\0\0\0\0" + struct.pack(">IIII", ct, ct, 600, int(seconds * 600))
    return (_box(b"ftyp", b"isom" + b"\0" * 8)
            + _box(b"moov", _box(b"mvhd", mvhd + b"\0" * 80)))


class RenamedDevice(ds.FolderDevice):
    """Presents its files under other names, for names no disk would allow."""

    def __init__(self, root, name, rename):
        super().__init__(root, name)
        self.rename = rename

    def walk(self):
        for f in super().walk():
            rel = self.rename.get(f.rel_path, f.rel_path)
            yield ds.DeviceFile(f.object_id, rel, rel, f.size, f.mtime)


def _rows(out):
    mf = pc.Manifest(str(out))
    rows = [dict(r) for r in mf.db.execute("SELECT * FROM files ORDER BY id")]
    mf.close()
    return rows


def _read(p):
    with open(str(p), "rb") as fh:
        return fh.read()


def test_into_source_keeps_the_device_layout(tmp_path):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    _write(card / "DCIM" / "100APPLE" / "IMG_1.JPG", b"one" * 20)
    os.makedirs(str(src))
    res = _apply(ds.FolderDevice(str(card), "Phone"), out, src=src,
                 to_library=False)
    assert res["new"] == 1
    assert _read(src / "Phone" / "DCIM" / "100APPLE" / "IMG_1.JPG") == b"one" * 20
    assert _rows(out) == [], "Source-only: the next consolidate indexes it"


def test_into_source_never_overwrites(tmp_path):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    _write(card / "DCIM" / "IMG_1.JPG", b"new" * 20)
    old = _write(src / "Phone" / "DCIM" / "IMG_1.JPG", b"old" * 20)
    _apply(ds.FolderDevice(str(card), "Phone"), out, src=src, to_library=False)
    assert _read(old) == b"old" * 20
    names = sorted(os.listdir(str(src / "Phone" / "DCIM")))
    assert len(names) == 2 and names[0] == "IMG_1.JPG"
    assert names[1].startswith("IMG_1_") and names[1].endswith(".JPG")
    assert _read(src / "Phone" / "DCIM" / names[1]) == b"new" * 20


def test_into_library_is_dated(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "DCIM" / "IMG_20210503_101500.jpg", b"d" * 33)
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert _read(out / "2021" / "05" / "IMG_20210503_101500.jpg") == b"d" * 33
    (row,) = _rows(out)
    assert (row["action"], row["copied"], row["verified"]) == ("copy", 1, 1)
    assert row["imported_run"] == "run1"
    assert row["dest"] == "2021/05/IMG_20210503_101500.jpg"
    assert row["src"] == "device:Phone/DCIM/IMG_20210503_101500.jpg"
    assert row["sha256"] and row["meta_done"] == 1


def test_undated_goes_to_unclassified_under_the_device(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    p = _write(card / "DCIM" / "x.jpg", b"u" * 21)
    os.utime(p, (100, 100))                     # 1970: discarded as a date
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert _read(out / "unclassified" / "Phone" / "DCIM" / "x.jpg") == b"u" * 21


def test_same_name_two_folders_same_month_both_kept(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "A" / "IMG_20210503_000000.jpg", b"a" * 30)
    _write(card / "B" / "IMG_20210503_000000.jpg", b"b" * 31)
    res = _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert res["new"] == 2
    got = sorted(_read(out / "2021" / "05" / n)
                 for n in os.listdir(str(out / "2021" / "05")))
    assert got == [b"a" * 30, b"b" * 31]


def test_illegal_and_long_device_names_are_sanitized(tmp_path):
    card, out, src = tmp_path / "card", tmp_path / "out", tmp_path / "src"
    os.makedirs(str(src))
    _write(card / "f1.jpg", b"1" * 40)
    _write(card / "f2.jpg", b"2" * 41)
    long_stem = "L" * 200
    dev = RenamedDevice(str(card), "My:Phone?", {
        "f1.jpg": "a:b?./IMG_1.jpg", "f2.jpg": f"DCIM/{long_stem}.jpg"})
    res = _apply(dev, out, src=src)
    assert (res["new"], res["errors"]) == (2, 0)
    rows = _rows(out)
    assert len(rows) == 2
    for r in rows:
        assert os.path.exists(pc.lp(r["src"]))
        full = os.path.join(str(out), r["dest"].replace("/", os.sep))
        assert len(full) <= pc.MAX_DEST_PATH
        assert os.path.exists(pc.lp(full))
        for part in r["dest"].split("/"):
            assert pc.sanitize_component(part) == part


def test_live_photo_video_follows_its_still(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "DCIM" / "IMG_20200214_120000.JPG", b"s" * 50)
    _write(card / "DCIM" / "IMG_20200214_120000.MOV",
           _mp4(_dt(2023, 7, 1, 12, 0, 0), 2.0))
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert sorted(_tree(out / "2020")) == [
        "02/IMG_20200214_120000.JPG", "02/IMG_20200214_120000.MOV"]


def test_lone_short_video_keeps_its_own_date(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "DCIM" / "clip.MOV", _mp4(_dt(2023, 7, 1, 12, 0, 0), 2.0))
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert _tree(out / "2023") == {"07/clip.MOV"}


def test_sidecar_is_renamed_with_its_parent(tmp_path):
    out = tmp_path / "out"
    first = tmp_path / "card1"
    _write(first / "IMG_20210503_000000.jpg", b"first" * 9)
    _apply(ds.FolderDevice(str(first), "Old"), out)
    card = tmp_path / "card"
    _write(card / "IMG_20210503_000000.jpg", b"second" * 9)
    _write(card / "IMG_20210503_000000.AAE", b"<plist/>")
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    names = sorted(os.listdir(str(out / "2021" / "05")))
    assert len(names) == 3
    suffixed = [n for n in names if n != "IMG_20210503_000000.jpg"]
    stems = {os.path.splitext(n)[0] for n in suffixed}
    assert len(stems) == 1 and stems.pop().startswith("IMG_20210503_000000_")
    assert {os.path.splitext(n)[1] for n in suffixed} == {".jpg", ".AAE"}


def test_both_targets_then_consolidate_copies_nothing_again(tmp_path):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    os.makedirs(str(src))
    _write(card / "DCIM" / "IMG_20210503_101500.jpg", b"both" * 11)
    _apply(ds.FolderDevice(str(card), "Phone"), out, src=src)
    (row,) = _rows(out)
    assert row["src"] == os.path.join(str(src), "Phone", "DCIM",
                                      "IMG_20210503_101500.jpg")
    pc.main(["run", "-i", str(src), "-o", str(out), "--apply"])
    assert os.listdir(str(out / "2021" / "05")) == ["IMG_20210503_101500.jpg"]
    rows = _rows(out)
    assert len(rows) == 1 and rows[0]["copied"] == 1
    assert rows[0]["dest"] == "2021/05/IMG_20210503_101500.jpg"
    mf = pc.Manifest(str(out))
    n_err = mf.db.execute("SELECT COUNT(*) FROM errors WHERE phase='apply'"
                          ).fetchone()[0]
    mf.close()
    assert n_err == 0


# --------------------------------------------------------------------------
# Task 5: the rest of the tool lives with rows that have no file in Source
# --------------------------------------------------------------------------
import builtins  # noqa: E402

from test_dedup import _picture  # noqa: E402


def _library_only(tmp_path, files):
    card, out = tmp_path / "card", tmp_path / "out"
    for rel, data in files.items():
        _write(card / rel, data)
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    return out


def test_consolidate_after_library_only_import_has_no_errors(tmp_path):
    out = _library_only(tmp_path, {"IMG_20210503_101500.jpg": b"lib" * 30,
                                   "IMG_20210504_101500.jpg": b"two" * 30})
    before = {r["id"]: (r["copied"], r["dest"]) for r in _rows(out)}
    src = tmp_path / "src"
    _write(src / "x" / "other.jpg", b"o" * 90)
    _write(src / "x" / "same-size.jpg", b"s" * 90)       # shares a size
    pc.main(["run", "-i", str(src), "-o", str(out), "--apply"])
    mf = pc.Manifest(str(out))
    errs = [tuple(r) for r in mf.db.execute(
        "SELECT phase, path, message FROM errors WHERE phase NOT IN "
        "('metadata')")]
    mf.close()
    assert errs == []
    after = {r["id"]: (r["copied"], r["dest"]) for r in _rows(out)}
    assert all(after[k] == v for k, v in before.items())


def test_name_match_and_dedup_never_open_a_device_src(tmp_path, monkeypatch):
    # Same name and same look as the imported picture: tier 3 compares them.
    card = tmp_path / "card"
    _picture(card / "IMG_1234.jpg", seed=5)
    out = tmp_path / "out"
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    src = tmp_path / "src"
    _picture(src / "a" / "IMG_1234 (1).jpg", seed=5, size=(320, 240))

    real_open = builtins.open

    def guarded(file, *a, **k):
        if isinstance(file, str) and "device:" in file:
            raise AssertionError(f"opened a device label: {file}")
        return real_open(file, *a, **k)

    monkeypatch.setattr(builtins, "open", guarded)
    pc.main(["run", "-i", str(src), "-o", str(out)])
    monkeypatch.undo()
    mf = pc.Manifest(str(out))
    errs = [tuple(r) for r in mf.db.execute("SELECT phase, path FROM errors")]
    rows = {r["src"]: dict(r) for r in mf.db.execute("SELECT * FROM files")}
    mf.close()
    assert errs == []
    imported = rows["device:Phone/IMG_1234.jpg"]
    resave = rows[os.path.join(str(src), "a", "IMG_1234 (1).jpg")]
    assert imported["dhash"] not in (None, "-"), "it was fingerprinted"
    assert (resave["action"], resave["dup_of"], resave["dup_tier"]) == \
        ("dup", imported["id"], 3), "the smaller re-save collapses into it"
    assert imported["action"] == "copy"


def test_audit_reports_but_does_not_repair_a_missing_device_file(tmp_path):
    out = _library_only(tmp_path, {"IMG_20210503_101500.jpg": b"gone" * 9})
    os.remove(str(out / "2021" / "05" / "IMG_20210503_101500.jpg"))
    assert _exit_code(["audit", "-o", str(out)]) == 1
    with open(str(out / "report_audit.csv"), encoding="utf-8") as fh:
        report = fh.read()
    assert "import from the device again" in report
    (row,) = _rows(out)
    assert row["action"] == "missing", "no copy job that could never run"

    # ... and that advice works: the next import puts it back.
    res = _apply(ds.FolderDevice(str(tmp_path / "card"), "Phone"), out)
    assert res["new"] == 1
    assert _read(out / "2021" / "05" / "IMG_20210503_101500.jpg") == b"gone" * 9
    assert _exit_code(["audit", "-o", str(out)]) == 0


def test_near_dupes_covers_imported_files(tmp_path):
    pytest.importorskip("imagehash")
    card = tmp_path / "card"
    _picture(card / "IMG_20210503_101500.jpg", seed=9)
    out = tmp_path / "out"
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert _exit_code(["near-dupes", "-o", str(out)]) == 0
    mf = pc.Manifest(str(out))
    n = mf.db.execute("SELECT COUNT(*) FROM nd").fetchone()[0]
    mf.close()
    assert n == 1


# --------------------------------------------------------------------------
# Task 6: the Windows Portable Devices backend (checked by hand on a phone)
# --------------------------------------------------------------------------
def test_device_wpd_imports_on_any_platform(monkeypatch):
    import device_wpd
    monkeypatch.setattr(device_wpd.sys, "platform", "darwin")
    with pytest.raises(device_wpd.DeviceUnavailable) as e:
        device_wpd.list_devices()
    assert "Windows" in str(e.value)


def test_device_unavailable_says_what_to_do():
    import device_wpd
    msg = str(device_wpd.DeviceUnavailable.for_device("Divya's iPhone"))
    assert "Divya's iPhone" in msg and "unlock" in msg and "Trust" in msg


def test_progress_json_reaches_the_app_when_run_as_a_script(tmp_path):
    """The app runs the command as a script, where photo_consolidate is
    __main__; the import must speak JSON on that same channel."""
    import json
    import subprocess
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "a.jpg", b"a" * 20)
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = subprocess.run(
        [sys.executable, os.path.join(here, "photo_consolidate.py"), "import",
         "-o", str(out), "--device-path", str(card), "--device-name", "Phone",
         "--to-library", "--progress-json"],
        capture_output=True, text=True, timeout=120)
    events = [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]
    done = [e for e in events if e.get("t") == "done"]
    assert done and done[-1]["on_device"] == 1 and done[-1]["to_check"] == 1
    assert not [l for l in p.stdout.splitlines()
                if l.startswith("[import]")], "every line is JSON"


# --------------------------------------------------------------------------
# Final review fixes
# --------------------------------------------------------------------------
def _manifest_path(out):
    return os.path.join(str(out), pc.MANIFEST_NAME)


def test_each_placed_file_is_committed_before_the_next_transfer(tmp_path):
    """Cancel terminates the process, so nothing after a placement may be
    left for a later commit: a library file with no row is a file the next
    consolidate can overwrite."""
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "IMG_20210503_000001.jpg", b"1" * 30)
    _write(card / "IMG_20210503_000002.jpg", b"2" * 31)
    seen = []

    class Peek(ds.FolderDevice):
        def open(self, f):
            if f.rel_path.endswith("2.jpg"):
                db = sqlite3.connect(_manifest_path(out))
                seen.append(db.execute("SELECT COUNT(*) FROM files").fetchone()[0])
                db.close()
            return super().open(f)

    _apply(Peek(str(card), "Phone"), out)
    assert seen == [1]


def test_an_untracked_file_in_the_way_is_never_overwritten(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    stray = _write(out / "2021" / "05" / "IMG_20210503_000000.jpg", b"mine" * 9)
    _write(card / "IMG_20210503_000000.jpg", b"phone" * 9)
    res = _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert (res["new"], res["errors"]) == (1, 0)
    assert _read(stray) == b"mine" * 9
    (row,) = _rows(out)
    assert row["dest"] != "2021/05/IMG_20210503_000000.jpg"
    assert _read(os.path.join(str(out), row["dest"])) == b"phone" * 9


def test_an_identical_untracked_file_is_adopted(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(out / "2021" / "05" / "IMG_20210503_000000.jpg", b"same" * 9)
    _write(card / "IMG_20210503_000000.jpg", b"same" * 9)
    res = _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert (res["new"], res["errors"]) == (1, 0)
    (row,) = _rows(out)
    assert row["dest"] == "2021/05/IMG_20210503_000000.jpg"
    assert os.listdir(str(out / "2021" / "05")) == ["IMG_20210503_000000.jpg"]


def test_cancel_stops_at_the_next_file(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    for n in "abc":
        _write(card / f"{n}.jpg", n.encode() * 30)

    class StopAfterFirst(CountingDevice):
        def open(self, f):
            fh = super().open(f)
            di.request_stop()           # what Cancel's signal handler does
            return fh

    dev = StopAfterFirst(str(card), "Phone")
    try:
        res = _apply(dev, out)
    finally:
        di.STOP.clear()
    assert dev.opens == 1 and res["new"] == 1 and res.get("stopped")
    mf = pc.Manifest(str(out))
    n = mf.db.execute("SELECT COUNT(*) FROM imported").fetchone()[0]
    mf.close()
    assert n == 1


class LyingSizeDevice(ds.FolderDevice):
    def walk(self):
        for f in super().walk():
            yield ds.DeviceFile(f.object_id, f.persistent_id, f.rel_path,
                                f.size - 7, f.mtime)   # sends more


def test_size_recorded_is_the_bytes_received(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "IMG_20210503_000000.jpg", b"z" * 40)
    _apply(LyingSizeDevice(str(card), "Phone"), out)
    (row,) = _rows(out)
    assert row["size"] == 40
    assert _exit_code(["audit", "-o", str(out)]) == 0


def test_audit_reports_an_edited_device_file_but_keeps_tracking_it(tmp_path):
    out = _library_only(tmp_path, {"IMG_20210503_101500.jpg": b"orig" * 9})
    lib_file = out / "2021" / "05" / "IMG_20210503_101500.jpg"
    _write(lib_file, b"rotated in place" * 5)
    assert _exit_code(["audit", "-o", str(out)]) == 1
    (row,) = _rows(out)
    assert (row["action"], row["copied"], row["dest"]) == \
        ("copy", 1, "2021/05/IMG_20210503_101500.jpg")
    mf = pc.Manifest(str(out))
    n = mf.db.execute("SELECT COUNT(*) FROM imported").fetchone()[0]
    mf.close()
    assert n == 1, "still checked: the next import must not bring it in again"


class ShortStreamDevice(ds.FolderDevice):
    def open(self, f):
        fh = super().open(f)
        data = fh.read(100)
        fh.close()
        import io
        return io.BytesIO(data)


def test_a_stream_that_ends_early_is_not_a_finished_file(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "IMG_20210503_000000.jpg", b"q" * 1000)
    res = _apply(ShortStreamDevice(str(card), "Phone"), out)
    assert (res["new"], res["errors"]) == (0, 1)
    assert _rows(out) == []
    assert not (out / "2021").exists()
    mf = pc.Manifest(str(out))
    n = mf.db.execute("SELECT COUNT(*) FROM imported").fetchone()[0]
    mf.close()
    assert n == 0, "the next import tries it again"


def test_import_errors_are_reported_and_then_cleared(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "a.jpg", b"a" * 30)
    _apply(FlakyDevice(str(card), "Phone", bad="a.jpg"), out)
    with open(str(out / "report_errors.csv"), encoding="utf-8-sig") as fh:
        assert "a.jpg" in fh.read()
    _apply(ds.FolderDevice(str(card), "Phone"), out)
    mf = pc.Manifest(str(out))
    n = mf.db.execute("SELECT COUNT(*) FROM errors WHERE phase='import'"
                      ).fetchone()[0]
    mf.close()
    assert n == 0


def test_long_names_keep_their_extension_and_kind(tmp_path):
    card, out, src = tmp_path / "card", tmp_path / "out", tmp_path / "src"
    os.makedirs(str(src))
    _write(card / "f.jpg", b"L" * 40)
    long_stem = "L" * 200
    _apply(RenamedDevice(str(card), "Phone", {"f.jpg": f"DCIM/{long_stem}.jpg"}),
           out, src=src)
    (row,) = _rows(out)
    assert (row["ext"], row["kind"]) == (".jpg", "picture")
    assert row["dest"].endswith(".jpg") and row["src"].endswith(".jpg")


def test_an_imported_copy_is_promoted_in_place_not_recopied(tmp_path):
    """A device row that lost an election, whose keeper then failed to copy,
    is already in the library: it becomes the keeper where it stands."""
    out = _library_only(tmp_path, {"IMG_20210503_101500.jpg": b"keep" * 9})
    mf = pc.Manifest(str(out))
    (dev,) = [dict(r) for r in mf.db.execute("SELECT * FROM files")]
    cur = mf.db.execute(
        "INSERT INTO files(src,parent,name,ext,size,mtime,kind,meta_done,sha256,"
        "action,dest,copied) VALUES(?,?,?,?,?,?,?,1,?,?,?,0)",
        (str(tmp_path / "gone" / "x.jpg"), str(tmp_path / "gone"), "x.jpg",
         ".jpg", 36, 1.0, "picture", dev["sha256"], "copy", "2021/05/x.jpg"))
    k = cur.lastrowid
    mf.db.execute("UPDATE files SET action='dup', dup_of=?, dup_tier=1 "
                  "WHERE id=?", (k, dev["id"]))
    mf.error(k, "apply", "", "copy: unreadable")
    mf.commit()
    args = pc.build_parser().parse_args(["apply", "-o", str(out), "--apply"])
    args.verify, args.workers = True, 1
    promoted = pc._promote_failed_keepers(mf, args)
    row = dict(mf.db.execute("SELECT * FROM files WHERE id=?",
                             (dev["id"],)).fetchone())
    mf.close()
    assert promoted == [], "nothing to copy: it is already in the library"
    assert (row["action"], row["copied"], row["dest"]) == \
        ("copy", 1, dev["dest"])


def test_import_refuses_when_the_library_drive_is_full(tmp_path, monkeypatch):
    card, out = tmp_path / "card", tmp_path / "out"
    _write(card / "a.jpg", b"a" * 3000)
    real = di.shutil.disk_usage
    monkeypatch.setattr(di.shutil, "disk_usage",
                        lambda p: real(p)._replace(free=4000))
    code = _exit_code(_import_argv(card, out, "--to-library", "--apply"))
    assert code == 2
    assert _rows(out) == []


class UnpluggedDevice(CountingDevice):
    def open(self, f):
        if self.opens >= 1:
            self.opens += 1
            raise ds.DeviceUnavailable("Phone went away")
        return super().open(f)


def test_an_unplugged_device_stops_the_run(tmp_path):
    card, out = tmp_path / "card", tmp_path / "out"
    for n in "abcd":
        _write(card / f"{n}.jpg", n.encode() * 30)
    dev = UnpluggedDevice(str(card), "Phone")
    res = _apply(dev, out)
    assert dev.opens == 2, "one failure is enough to know it is gone"
    assert (res["new"], res["errors"]) == (1, 1) and res.get("stopped")


def test_an_unreachable_device_is_a_plain_error(tmp_path, monkeypatch, capsys):
    class Gone:
        name = "Phone"

        def walk(self):
            raise ds.DeviceUnavailable("Connect Phone and unlock it.")
            yield

    monkeypatch.setattr(di, "open_device", lambda *a: Gone())
    card = tmp_path / "card"
    os.makedirs(str(card))
    code = _exit_code(_import_argv(card, tmp_path / "out", "--to-library"))
    assert code == 2
    assert "unlock it" in capsys.readouterr().out


def test_the_split_plan_still_shows_what_it_keeps():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "ui", "static", "app.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert 'add("Kept in place", fmtNum(r.kept));' in js


# --------------------------------------------------------------------------
# Into Source goes to a chosen folder inside Source
# --------------------------------------------------------------------------
def test_into_source_uses_the_chosen_folder(tmp_path):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    _write(card / "DCIM" / "100APPLE" / "IMG_1.JPG", b"one" * 20)
    target = src / "Backups" / "Phone backup"
    os.makedirs(str(src))
    opts = di.ImportOptions(device_name="Phone", to_source=True,
                            to_library=False, source_root=str(src),
                            output_root=str(out), source_subdir=str(target))
    mf = pc.Manifest(str(out))
    dev = ds.FolderDevice(str(card), "Phone")
    di.run_import(mf, dev, opts, di.plan_import(mf, dev, opts), "r")
    mf.close()
    assert _read(target / "DCIM" / "100APPLE" / "IMG_1.JPG") == b"one" * 20
    assert not (src / "Phone").exists()


def test_import_folder_must_be_inside_source(tmp_path, capsys):
    card, src = tmp_path / "card", tmp_path / "src"
    _write(card / "a.jpg")
    os.makedirs(str(src))
    code = _exit_code(_import_argv(card, tmp_path / "out", "--to-source",
                                   "--source-subdir", str(tmp_path / "elsewhere"),
                                   src=src))
    assert code == 2
    assert "inside Source" in capsys.readouterr().out


def test_import_folder_is_created_and_consolidate_copies_nothing_again(tmp_path):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    os.makedirs(str(src))
    _write(card / "DCIM" / "IMG_20210503_101500.jpg", b"both" * 11)
    target = src / "Phone backup"
    assert _exit_code(_import_argv(card, out, "--to-source", "--to-library",
                                   "--source-subdir", str(target), "--apply",
                                   src=src)) == 0
    assert _read(target / "DCIM" / "IMG_20210503_101500.jpg") == b"both" * 11
    pc.main(["run", "-i", str(src), "-o", str(out), "--apply"])
    assert os.listdir(str(out / "2021" / "05")) == ["IMG_20210503_101500.jpg"]
    assert len(_rows(out)) == 1


# --------------------------------------------------------------------------
# Into Source without the device's folders
# --------------------------------------------------------------------------
def _flat_import(tmp_path, files, existing=None):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    target = src / "Phone backup"
    os.makedirs(str(target))
    for rel, data in files.items():
        _write(card / rel, data)
    for name, data in (existing or {}).items():
        _write(target / name, data)
    code = _exit_code(_import_argv(card, out, "--to-source", "--flat",
                                   "--source-subdir", str(target), "--apply",
                                   src=src))
    return code, target


def test_flat_puts_every_file_straight_in_the_folder(tmp_path):
    code, target = _flat_import(tmp_path, {
        "DCIM/100APPLE/IMG_0001.JPG": b"first" * 9,
        "DCIM/101APPLE/IMG_0002.JPG": b"second" * 9})
    assert code == 0
    assert sorted(os.listdir(str(target))) == ["IMG_0001.JPG", "IMG_0002.JPG"]


def test_flat_keeps_both_when_two_folders_share_a_name(tmp_path):
    code, target = _flat_import(tmp_path, {
        "DCIM/100APPLE/IMG_0001.JPG": b"first" * 9,
        "DCIM/101APPLE/IMG_0001.JPG": b"other" * 9})
    assert code == 0
    names = sorted(os.listdir(str(target)))
    assert len(names) == 2 and names[0] == "IMG_0001.JPG"
    got = sorted(_read(target / n) for n in names)
    assert got == sorted([b"first" * 9, b"other" * 9])


def test_flat_adds_nothing_for_a_photo_already_copied_there(tmp_path):
    """What Windows Photos already put in the folder is not copied again."""
    code, target = _flat_import(
        tmp_path, {"DCIM/100APPLE/IMG_0001.JPG": b"same" * 9},
        existing={"IMG_0001.JPG": b"same" * 9})
    assert code == 0
    assert os.listdir(str(target)) == ["IMG_0001.JPG"]


# --------------------------------------------------------------------------
# Free space: only what is actually new needs room
# --------------------------------------------------------------------------
def _fake_disk(monkeypatch, cap, under):
    """A drive of `cap` bytes whose used space is the pictures under `under`."""
    real = di.shutil.disk_usage

    def used():
        n = 0
        for root, _, files in os.walk(str(under)):
            n += sum(os.path.getsize(os.path.join(root, f)) for f in files
                     if f.lower().endswith((".jpg", ".part")))
        return n

    monkeypatch.setattr(di.shutil, "disk_usage",
                        lambda p: real(p)._replace(free=max(0, cap - used())))
    monkeypatch.setattr(di, "FREE_RESERVE", 0)


def test_files_already_backed_up_need_no_free_space(tmp_path, monkeypatch):
    card, src, out = tmp_path / "card", tmp_path / "src", tmp_path / "out"
    for n in "abc":
        _write(src / "Phone backup" / f"IMG_2021050{ord(n) - 96}_101500.jpg",
               n.encode() * 3000)
        _write(card / "DCIM" / f"IMG_2021050{ord(n) - 96}_101500.jpg",
               n.encode() * 3000)
    pc.main(["run", "-i", str(src), "-o", str(out), "--apply"])
    # Room for one file at a time, nowhere near room for all three.
    _fake_disk(monkeypatch, cap=9000 + 6500, under=out)
    code = _exit_code(_import_argv(card, out, "--to-library", "--to-source",
                                   "--apply", src=src))
    assert code == 0
    mf = pc.Manifest(str(out))
    known = mf.db.execute("SELECT COUNT(*) FROM imported WHERE outcome='known'"
                          ).fetchone()[0]
    mf.close()
    assert known == 3


def test_import_stops_cleanly_when_the_drive_fills_up(tmp_path, monkeypatch):
    card, out = tmp_path / "card", tmp_path / "out"
    for i in (1, 2, 3):
        _write(card / f"IMG_2021050{i}_101500.jpg", bytes([i]) * 3000)
    # Each new file needs room for its staged copy and its library copy.
    _fake_disk(monkeypatch, cap=10000, under=out)
    res = _apply(ds.FolderDevice(str(card), "Phone"), out)
    assert res["new"] == 2 and res.get("stopped")
    mf = pc.Manifest(str(out))
    msgs = [r[0] for r in mf.db.execute(
        "SELECT message FROM errors WHERE phase='import'")]
    mf.close()
    assert len(msgs) == 1 and "free space" in msgs[0]
