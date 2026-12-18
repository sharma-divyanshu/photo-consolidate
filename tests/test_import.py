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
    errs = mf.db.execute("SELECT phase, path FROM errors").fetchall()
    mf.close()
    assert ledger == {"a.jpg", "c.jpg"}
    assert [tuple(e) for e in errs] == [("import", "b.jpg")]
