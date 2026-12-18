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
