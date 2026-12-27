"""Keeping the original folders, and grouping the gallery by date instead.

    python -m pytest tests/test_layout.py -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import photo_consolidate as pc  # noqa: E402
from test_dedup import _failing_keeper, _picture, _planned  # noqa: E402

KEEP = "--keep-folders"
JAN_2015 = 1420113600


def _photo(path, seed, taken=None, mtime=JAN_2015):
    """A picture with an EXIF date, or with only a file date to go on."""
    _picture(path, seed)
    if taken:
        from PIL import Image
        im = Image.open(str(path))
        im.load()
        exif = im.getexif()
        exif[0x0132] = taken
        im.save(str(path), "JPEG", quality=92, exif=exif)
    os.utime(str(path), (mtime, mtime))


def _tree(root):
    got = set()
    for dp, _d, names in os.walk(pc.lp(str(root))):
        for n in names:
            rel = os.path.relpath(os.path.join(dp, n), pc.lp(str(root)))
            if not n.startswith((".photo_consolidate", "report_")):
                got.add(rel.replace(os.sep, "/"))
    return got


# --------------------------------------------------------------------------
# consolidate
# --------------------------------------------------------------------------
def test_every_photo_stays_in_the_folder_it_was_found_in(tmp_path):
    src = tmp_path / "src"
    _photo(src / "Trips" / "Goa" / "dated.jpg", 1, "2019:07:14 10:00:00")
    _photo(src / "Trips" / "Goa" / "guessed.jpg", 2)
    _photo(src / "Trips" / "undated.jpg", 3, mtime=0)
    _photo(src / "top.jpg", 4, mtime=0)
    rows = _planned(tmp_path, KEEP, "--apply")
    want = {"Trips/Goa/dated.jpg", "Trips/Goa/guessed.jpg",
            "Trips/undated.jpg", "top.jpg"}
    assert {r["dest"] for r in rows.values()} == want
    assert _tree(tmp_path / "out") == want
    text = (tmp_path / "out" / "report_summary.txt").read_text("utf-8")
    assert "unclassified" not in text and "no usable date" in text


def test_without_the_option_photos_are_still_sorted_by_date(tmp_path):
    src = tmp_path / "src"
    _photo(src / "Goa" / "dated.jpg", 1, "2019:07:14 10:00:00")
    _photo(src / "Goa" / "undated.jpg", 2, mtime=0)
    rows = _planned(tmp_path)
    assert rows["Goa/dated.jpg"]["dest"] == "2019/07/dated.jpg"
    assert rows["Goa/undated.jpg"]["dest"] == "unclassified/Goa/undated.jpg"


def test_a_duplicate_is_kept_once_in_its_own_folder(tmp_path):
    src = tmp_path / "src"
    _photo(src / "Goa" / "a.jpg", 1, "2019:07:14 10:00:00")
    (src / "Backup of phone").mkdir()
    (src / "Backup of phone" / "a.jpg").write_bytes(
        (src / "Goa" / "a.jpg").read_bytes())
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {"Goa/a.jpg"}


def test_sidecars_and_live_photos_stay_beside_their_picture(tmp_path):
    src = tmp_path / "src"
    _photo(src / "Goa" / "IMG_1.jpg", 1, "2019:07:14 10:00:00")
    (src / "Goa" / "IMG_1.xmp").write_bytes(b"<x/>")
    (src / "Goa" / "IMG_1.mov").write_bytes(b"not really a movie" * 9)
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {"Goa/IMG_1.jpg", "Goa/IMG_1.xmp",
                                       "Goa/IMG_1.mov"}


def test_folders_that_clean_up_to_one_name_do_not_overwrite(tmp_path):
    taken = {}
    root = str(tmp_path)
    for i, sha in enumerate(("a" * 64, "b" * 64)):
        rel = pc._place(taken, "", "x", ".jpg", root, None,
                        {"id": None, "src": f"s{i}", "sha256": sha})
        assert not rel.startswith("/")
    assert set(taken) == {"x.jpg", "x_bbbbbb.jpg"}


def test_a_very_deep_folder_keeps_its_path_and_a_usable_name(tmp_path):
    deep = "/".join(["a folder with a rather long name %d" % i
                     for i in range(9)])
    name = "a photo with a name that is long too.jpg"
    folder = os.path.join(str(tmp_path), "src", *deep.split("/"))
    os.makedirs(pc.lp(folder))
    _photo(tmp_path / "p.jpg", 1)
    with open(pc.lp(os.path.join(folder, name)), "wb") as fh:
        fh.write((tmp_path / "p.jpg").read_bytes())
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {f"{deep}/{name[:16].rstrip()}.jpg"}


def test_switching_the_option_leaves_copied_files_where_they_are(tmp_path):
    src = tmp_path / "src"
    _photo(src / "Goa" / "a.jpg", 1, "2019:07:14 10:00:00")
    _planned(tmp_path, "--apply")
    _photo(src / "Goa" / "b.jpg", 2, "2019:07:15 10:00:00")
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {"2019/07/a.jpg", "Goa/b.jpg"}


def test_a_replacement_keeper_goes_in_its_own_folder(tmp_path):
    """The plan remembers the layout, so a bare `apply` needs no flag."""
    mf, args, src = _failing_keeper(tmp_path)
    mf.db.execute("UPDATE files SET dest='a/pic.jpg' WHERE id=1")
    mf.set("layout", "folders")
    mf.set("input_root", str(src))
    pc.phase_apply(mf, args)
    mf.close()
    assert _tree(tmp_path / "out") == {"b/pic.jpg"}


# --------------------------------------------------------------------------
# importing from a device
# --------------------------------------------------------------------------
def _import(tmp_path, *extra):
    return pc.main(["import", "-o", str(tmp_path / "out"), "--device-path",
                    str(tmp_path / "card"), "--device-name", "Phone",
                    "--to-library", "--apply", *extra])


def test_an_import_keeps_the_devices_folders(tmp_path):
    _photo(tmp_path / "card" / "DCIM" / "100" / "a.jpg", 1,
           "2019:07:14 10:00:00")
    _photo(tmp_path / "card" / "b.jpg", 2, mtime=0)
    assert _import(tmp_path, KEEP) == 0
    assert _tree(tmp_path / "out") == {"Phone/DCIM/100/a.jpg", "Phone/b.jpg"}


def test_an_import_into_both_puts_the_file_in_the_same_place(tmp_path):
    _photo(tmp_path / "card" / "DCIM" / "a.jpg", 1, "2019:07:14 10:00:00")
    src = tmp_path / "src"
    src.mkdir()
    assert _import(tmp_path, KEEP, "--to-source", "-i", str(src),
                   "--source-subdir", str(src / "New"), "--flat") == 0
    assert _tree(src) == {"New/a.jpg"} == _tree(tmp_path / "out")


def test_a_live_video_is_no_surer_of_its_date_than_its_still(tmp_path,
                                                             monkeypatch):
    _photo(tmp_path / "card" / "IMG_1.jpg", 1)           # a file date only
    (tmp_path / "card" / "IMG_1.mov").write_bytes(b"movie" * 50)
    monkeypatch.setattr(pc, "read_video_meta", lambda p, e: (None, 2.0))
    assert _import(tmp_path, KEEP) == 0
    mf = pc.Manifest(str(tmp_path / "out"))
    got = {r["name"]: r["ts_source"] for r in mf.db.execute(
        "SELECT name,ts_source FROM files")}
    mf.close()
    assert got == {"IMG_1.jpg": "fs_mtime", "IMG_1.mov": "fs_mtime"}
