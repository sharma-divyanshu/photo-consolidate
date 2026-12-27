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


def _twins(src, *folders):
    """The same picture, byte for byte, in each folder."""
    _photo(src / folders[0] / "a.jpg", 1, "2019:07:14 10:00:00")
    for f in folders[1:]:
        (src / f).mkdir(parents=True)
        (src / f / "a.jpg").write_bytes((src / folders[0] / "a.jpg").read_bytes())


def test_backup_style_folder_names_are_recognised():
    for yes in ("Backup", "Trips/old backups", "PhotoBackup2019", "back-up",
                "Goa - Copy", "Goa - Copy (2)", "Copy of Goa", "goa_copy",
                "Copies/Goa", "Duplicates"):
        assert pc.backup_folders(yes) == 1, yes
    for no in ("", "Trips/Goa", "Copyright", "Photocopying", "Backpacking"):
        assert pc.backup_folders(no) == 0, no
    assert pc.backup_folders("Backup/Goa - Copy") == 2


def test_the_copy_outside_a_backup_folder_is_kept(tmp_path):
    _twins(tmp_path / "src", "Backup", "Trips/Goa in the summer")
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {"Trips/Goa in the summer/a.jpg"}


def test_a_source_that_is_itself_called_backup_changes_nothing(tmp_path):
    root = tmp_path / "Backup"
    _twins(root / "src", "Backup", "Trips/Goa")
    _planned(root, KEEP, "--apply")
    assert _tree(root / "out") == {"Trips/Goa/a.jpg"}


def test_a_better_copy_in_a_backup_folder_still_wins(tmp_path):
    src = tmp_path / "src"
    _twins(src, "Backup", "Trips/Goa")
    from PIL import Image
    im = Image.open(str(src / "Trips/Goa/a.jpg"))
    # The same picture data with its EXIF gone: the poorer of the two.
    data = (src / "Trips/Goa/a.jpg").read_bytes()
    exif = im.info["exif"]
    im.close()
    at = data.index(exif) - 4
    (src / "Trips/Goa/a.jpg").write_bytes(data[:at] + data[at + 4 + len(exif):])
    os.utime(str(src / "Trips/Goa/a.jpg"), (JAN_2015, JAN_2015))
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {"Backup/a.jpg"}


def test_with_date_folders_the_kept_copy_is_chosen_as_before(tmp_path):
    _twins(tmp_path / "src", "Backup", "Trips/Goa")
    rows = _planned(tmp_path)
    assert rows["Backup/a.jpg"]["action"] == "copy"


def test_switching_the_option_never_copies_a_photo_twice(tmp_path):
    _twins(tmp_path / "src", "Backup", "Trips/Goa")
    _planned(tmp_path, "--apply")
    _planned(tmp_path, KEEP, "--apply")
    assert _tree(tmp_path / "out") == {"2019/07/a.jpg"}


def test_a_replacement_keeper_also_avoids_backup_folders(tmp_path):
    mf, args, src = _failing_keeper(tmp_path)
    (src / "Trips").mkdir()
    (src / "Trips" / "pic.jpg").write_bytes(b"y" * 10)
    (src / "b").rename(src / "bak")
    mf.db.execute("UPDATE files SET dest='a/pic.jpg' WHERE id=1")
    mf.db.execute("UPDATE files SET src=?,parent=? WHERE id=2",
                  (str(src / "bak" / "pic.jpg"), str(src / "bak")))
    mf.db.execute(
        "INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,action,"
        "copied,dup_of,dup_tier) VALUES(3,?,?,'pic.jpg','.jpg',10,1.0,"
        "'picture','dup',0,1,1)",
        (str(src / "Trips" / "pic.jpg"), str(src / "Trips")))
    mf.set("layout", "folders")
    mf.set("input_root", str(src))
    pc.phase_apply(mf, args)
    mf.close()
    assert _tree(tmp_path / "out") == {"Trips/pic.jpg"}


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


# --------------------------------------------------------------------------
# the gallery, grouped by date
# --------------------------------------------------------------------------
UNSURE = "Date uncertain"


def _gallery(tmp_path, rows):
    """rows: (id, name, kind, ts, ts_source, pair_of); all in the library."""
    from ui.library import Library
    out = str(tmp_path / "out")
    mf = pc.Manifest(out)
    for i, name, kind, ts, source, pair in rows:
        mf.db.execute(
            "INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,ts,"
            "ts_source,pair_of,action,copied,dest) "
            "VALUES(?,?,'/src/Goa',?,?,1,1.0,?,?,?,?,'copy',1,?)",
            (i, f"/src/Goa/{name}", name, os.path.splitext(name)[1], kind, ts,
             source, pair, f"Goa/{name}"))
    mf.commit()
    mf.close()
    return Library({"output_dir": out, "nonphoto_dir": str(tmp_path / "np")})


def _groups(lib, view="library", **kw):
    got = lib.folders(view=view, group="date", max_age=0, **kw)
    return {f["dir"]: f["count"] for f in got["folders"]}


def _names(lib, folder, limit=200, view="library", **kw):
    names, cursor = [], None
    for _ in range(100):
        page = lib.page(view=view, folder=folder, group="date", limit=limit,
                        cursor=cursor, **kw)
        names += [i["name"] for i in page["items"]]
        cursor = page["next"]
        if not cursor:
            return names
    raise AssertionError("paging never ended")


MIXED = [(1, "jun30.jpg", "picture", "2019-06-30 23:59:59", "exif_original", None),
         (2, "jul01.jpg", "picture", "2019-07-01 00:00:00", "filename", None),
         (3, "jul31.jpg", "picture", "2019-07-31 23:59:59", "exif_original", None),
         (4, "clip.mp4", "video", "2019-07-10 08:00:00", "video_meta", None),
         (5, "guess1.jpg", "picture", "2019-07-05 00:00:00", "fs_mtime", None),
         (6, "guess2.jpg", "picture", "2022-01-05 00:00:00", "fs_mtime", None),
         (7, "none1.jpg", "picture", None, "none", None),
         (8, "none2.jpg", "picture", None, "none", None)]


def test_months_hold_real_dates_and_guesses_stand_apart(tmp_path):
    lib = _gallery(tmp_path, MIXED)
    assert _groups(lib) == {"2019/06": 1, "2019/07": 3, UNSURE: 4}
    assert _groups(lib, kind="video") == {"2019/07": 1}
    assert _groups(lib, q="guess") == {UNSURE: 2}


def test_paging_a_date_group_returns_every_file_once(tmp_path):
    lib = _gallery(tmp_path, MIXED)
    unsure = ["guess1.jpg", "guess2.jpg", "none1.jpg", "none2.jpg"]
    for limit in (1, 2, 3, 200):
        for sort in ("date", "name"):
            for desc in (False, True):
                kw = dict(limit=limit, sort=sort, desc=desc)
                assert sorted(_names(lib, "2019/07", **kw)) == \
                    ["clip.mp4", "jul01.jpg", "jul31.jpg"]
                assert sorted(_names(lib, UNSURE, **kw)) == unsure


def test_both_halves_of_a_live_photo_share_the_stills_group(tmp_path):
    lib = _gallery(tmp_path, [
        (1, "a.jpg", "picture", "2019-07-01 10:00:00", "exif_original", 2),
        (2, "a.mov", "video", "2022-03-03 10:00:00", "fs_mtime", 1),
        (3, "b.jpg", "picture", "2022-03-03 10:00:00", "fs_mtime", 4),
        (4, "b.mov", "video", "2019-08-01 10:00:00", "video_meta", 3)])
    assert _groups(lib) == {"2019/07": 2, UNSURE: 2}
    assert sorted(_names(lib, "2019/07", limit=1)) == ["a.jpg", "a.mov"]
    assert sorted(_names(lib, UNSURE, limit=1)) == ["b.jpg", "b.mov"]


def test_a_pending_move_is_listed_under_its_photos_month(tmp_path):
    import clean_library as cl
    import sqlite3
    lib = _gallery(tmp_path, MIXED)
    out, np = str(tmp_path / "out"), str(tmp_path / "np")
    os.makedirs(np)
    paths = [os.path.join(out, "Goa", n) for n in ("jul01.jpg", "none1.jpg")]
    os.makedirs(os.path.dirname(paths[0]))
    db = sqlite3.connect(cl.state_path_for(None, np, None))
    db.execute("CREATE TABLE seen(src TEXT PRIMARY KEY, size INTEGER, "
               "mtime REAL, verdict TEXT, label TEXT, p_photo REAL, "
               "p_label REAL, reason TEXT, moved_to TEXT, "
               "applied INTEGER, plan_key TEXT, excluded INTEGER DEFAULT 0)")
    for p in paths:
        open(p, "wb").write(b"x")
        db.execute("INSERT INTO seen(src,size,verdict,label,applied) "
                   "VALUES(?,1,'move','memes',0)", (p,))
    db.commit()
    db.close()
    assert _groups(lib, "pending") == {"2019/07": 1, UNSURE: 1}
    assert _names(lib, "2019/07", view="pending") == ["jul01.jpg"]
    assert _names(lib, UNSURE, view="pending") == ["none1.jpg"]


def test_views_without_dates_go_on_grouping_by_folder(tmp_path):
    lib = _gallery(tmp_path, MIXED)
    mf = pc.Manifest(str(tmp_path / "out"))
    mf.db.execute("INSERT INTO nd(path,cluster,cluster_size) "
                  "VALUES('/out/Goa/a.jpg',1,2)")
    mf.commit()
    mf.close()
    assert _groups(lib, "neardupes") == {"/out/Goa": 1}


def test_grouping_by_folder_is_unchanged(tmp_path):
    lib = _gallery(tmp_path, MIXED)
    assert [f["dir"] for f in lib.folders()["folders"]] == ["Goa"]
    assert len(lib.page(folder="Goa")["items"]) == len(MIXED)


def test_the_app_passes_the_setting_on():
    from ui import config
    from ui.jobs import build_command
    cfg = dict(config.DEFAULTS, source_dir="/s", output_dir="/o",
               device_path="/card", device_name="Phone")
    for action in ("consolidate", "import"):
        for apply in (False, True):
            assert KEEP not in build_command(action, cfg, apply=apply)
            assert KEEP in build_command(action, dict(cfg, keep_folders=True),
                                         apply=apply)
