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
