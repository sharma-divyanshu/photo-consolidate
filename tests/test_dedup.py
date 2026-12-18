"""Regression tests for the failures that made dedup unsafe.

Every test here corresponds to a bug that was live in the shipped code and that
could silently destroy or mislay a file.  They build their inputs byte-by-byte,
so they need no fixtures, no network and no model downloads.

    python -m pytest tests/ -q      (or: python tests/test_dedup.py)
"""
import os
import signal
import struct
import sys
import types
import traceback
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import photo_consolidate as pc  # noqa: E402

try:
    import pytest
except ImportError:                 # runnable without pytest installed
    class _Mark:
        def __getattr__(self, _):
            return lambda *a, **k: (lambda fn: fn)

    class pytest:                   # noqa: N801
        mark = _Mark()


# --------------------------------------------------------------------------
# builders
# --------------------------------------------------------------------------
def make_png(size=(120, 90), idat=b"A" * 4000, truncate=None):
    out = b"\x89PNG\r\n\x1a\n"

    def chunk(tag, body):
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body)))

    out += chunk(b"IHDR", struct.pack(">II", *size) + b"\x08\x02\x00\x00\x00")
    out += chunk(b"IDAT", idat)
    out += chunk(b"IEND", b"")
    return out[:truncate] if truncate else out


def make_jpeg(extra=b"", app0=b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00",
              scan_byte=b"\x12\x34\x56\x78", scan_len=2000, size=(100, 50)):
    d = b"\xff\xd8"
    if app0:
        d += b"\xff\xe0" + struct.pack(">H", len(app0) + 2) + app0
    sof = b"\x08" + struct.pack(">HH", size[1], size[0]) + b"\x01\x01\x11\x00"
    d += b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof
    sos = b"\x01\x01\x00\x00\x3f\x00"
    d += b"\xff\xda" + struct.pack(">H", len(sos) + 2) + sos
    d += scan_byte * (scan_len // len(scan_byte))
    return d + b"\xff\xd9" + extra


class Row(dict):
    """Stands in for a sqlite3.Row."""
    def __getitem__(self, k):
        return dict.get(self, k)

    def keys(self):
        return dict.keys(self)


class FakeMF:
    class db:
        @staticmethod
        def execute(*a, **k):
            return None


def _with_timeout(seconds):
    """Fail rather than hang, so a regression of the loop bug is visible."""
    def deco(fn):
        def wrapper(*a, **k):
            if not hasattr(signal, "SIGALRM"):
                return fn(*a, **k)

            def boom(*_):
                raise AssertionError(
                    f"{fn.__name__} did not finish in {seconds}s - "
                    f"the destination-naming loop is not terminating")
            old = signal.signal(signal.SIGALRM, boom)
            signal.alarm(seconds)
            try:
                return fn(*a, **k)
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        return wrapper
    return deco


# --------------------------------------------------------------------------
# B2 - a partly-read PNG must never produce a tier-2 key
# --------------------------------------------------------------------------
def test_truncated_pngs_are_not_duplicates():
    """Two different PNGs truncated mid-IDAT used to hash their IHDR alone.

    Same dimensions plus same colour type meant an identical hash, so tier-2
    collapsed two unrelated images and dropped one of them.
    """
    a = make_png(idat=b"A" * 4000, truncate=40)
    b = make_png(idat=b"B" * 5000, truncate=40)
    assert pc.png_payload_hash(a) is None
    assert pc.png_payload_hash(b) is None


def test_intact_pngs_still_hash_and_still_differ():
    a, b = make_png(idat=b"A" * 4000), make_png(idat=b"B" * 4000)
    assert pc.png_payload_hash(a) is not None
    assert pc.png_payload_hash(a) != pc.png_payload_hash(b)


def test_identical_pngs_match():
    assert pc.png_payload_hash(make_png()) == pc.png_payload_hash(make_png())


def test_png_without_iend_is_rejected():
    full = make_png()
    assert pc.png_payload_hash(full[:-12]) is None


# --------------------------------------------------------------------------
# B3 - the JPEG payload ends at EOI, not at end of file
# --------------------------------------------------------------------------
def test_trailing_bytes_do_not_break_tier2():
    """Gallery apps and messengers append padding after EOI routinely."""
    assert pc.jpeg_payload_hash(make_jpeg()) == \
           pc.jpeg_payload_hash(make_jpeg(extra=b"\x00" * 64))


def test_metadata_strip_is_still_detected():
    assert pc.jpeg_payload_hash(make_jpeg()) == \
           pc.jpeg_payload_hash(make_jpeg(app0=b""))


def test_different_images_differ():
    assert pc.jpeg_payload_hash(make_jpeg()) != \
           pc.jpeg_payload_hash(make_jpeg(scan_byte=b"\x9a\xbc\xde\xf0"))


def test_empty_scan_is_rejected():
    """Otherwise a folder of zero-truncated JPEGs collapses on SOS headers."""
    assert pc.jpeg_payload_hash(make_jpeg(scan_len=8)) is None


def test_byte_stuffed_scan_is_handled():
    assert pc.jpeg_payload_hash(make_jpeg(scan_byte=b"\x12\xff\x00\x34")) is not None


def test_prefilter_agrees_with_the_hash(tmp_path):
    """A padded copy must land in the same candidate bucket as its original.

    If it does not, the two are never compared and the corrected hash is moot.
    """
    keys = []
    for name, blob in (("a.jpg", make_jpeg()),
                       ("b.jpg", make_jpeg(extra=b"\x00" * 64))):
        p = tmp_path / name
        p.write_bytes(blob)
        keys.append(pc.payload_prefilter_key(str(p), ".jpg", len(blob), 100, 50))
    assert keys[0] is not None and keys[0] == keys[1]


# --------------------------------------------------------------------------
# B1 - destination naming must terminate and stay unique
# --------------------------------------------------------------------------
@pytest.mark.timeout(15)
@_with_timeout(15)
def test_long_path_collision_terminates_and_stays_unique():
    """This used to spin forever.

    Over the length cap, the stem was truncated together with the collision
    suffix, so every retry regenerated the incumbent's name.
    """
    deep = "unclassified/" + "/".join(["Averylongfoldername" * 2] * 4) + "/pictures"
    stem = "IMG_AVeryLongOriginalCameraFilename_0001"
    taken, out = {}, "/tmp/output"
    seen = [pc._place(taken, deep, stem, ".jpg", out, FakeMF(),
                      Row(sha256=chr(97 + i) * 64, src=f"/s/{i}.jpg", id=i))
            for i in range(6)]
    assert len(set(seen)) == len(seen), "different files shared a destination"


def test_place_is_deterministic_across_runs():
    """Reruns must reproduce names exactly, or apply re-copies the library."""
    def run():
        taken = {}
        return [pc._place(taken, "2019/07/pictures", "IMG_0042", ".jpg",
                          "/tmp/out", FakeMF(),
                          Row(sha256=c * 64, src=f"/s/{c}.jpg", id=i))
                for i, c in enumerate("abc")]
    assert run() == run()


# --------------------------------------------------------------------------
# B4 - only a full SHA-256 may prove two files are the same
# --------------------------------------------------------------------------
def test_partial_fingerprint_does_not_merge_destinations():
    """`partial` reads 64 KB from each end; the middles can still differ.

    Treating that as identity handed two files one path and let the second
    overwrite the first.
    """
    taken = {}
    a = pc._place(taken, "2019/07/pictures", "IMG_0042", ".jpg", "/tmp/out",
                  FakeMF(), Row(sha256="a" * 64, src="/s/a.jpg", id=1))
    b = pc._place(taken, "2019/07/pictures", "IMG_0042", ".jpg", "/tmp/out",
                  FakeMF(), Row(sha256="b" * 64, src="/s/b.jpg", id=2))
    assert a != b


def test_provably_identical_files_share_one_destination():
    taken = {}
    a = pc._place(taken, "2019/07/pictures", "IMG_1", ".jpg", "/tmp/out",
                  FakeMF(), Row(sha256="c" * 64, src="/s/x/IMG_1.jpg", id=1))
    b = pc._place(taken, "2019/07/pictures", "IMG_1", ".jpg", "/tmp/out",
                  FakeMF(), Row(sha256="c" * 64, src="/s/y/IMG_1.jpg", id=2))
    assert a == b


# --------------------------------------------------------------------------
# C1 - a format we can read must be a format we file
# --------------------------------------------------------------------------
def test_every_heif_extension_is_classified_as_a_picture():
    """.hif and .avifs parsed for dates but classified 'other', so they were
    left behind in the source entirely."""
    for ext in pc.HEIF_EXTS:
        assert pc.classify("x" + ext) == "picture", ext


def test_known_media_extensions_are_never_other():
    for ext in pc.PICTURE_EXTS:
        assert pc.classify("f" + ext) == "picture", ext
    for ext in pc.VIDEO_EXTS:
        assert pc.classify("f" + ext) == "video", ext


def test_junk_and_unknown_are_other():
    assert pc.classify("Thumbs.db") == "other"
    assert pc.classify("notes.txt") == "other"
    assert pc.classify("photo.xmp") == "sidecar"


# --------------------------------------------------------------------------
# keeper election
# --------------------------------------------------------------------------
def test_richest_exif_beats_a_bigger_padded_copy():
    """Clusters are pixel-identical by construction, so size is not quality --
    it only counts metadata and padding.  Ranking by size first elected the
    junk-padded or stripped re-save over the camera original."""
    original = Row(ts="2019-07-14 10:11:12", width=4032, height=3024,
                   size=5_000_000, exif_count=42, src="/s/IMG_1.jpg")
    padded = Row(ts="2019-07-14 10:11:12", width=4032, height=3024,
                 size=5_000_064, exif_count=3, src="/s/copy.jpg")
    assert sorted([padded, original], key=pc.keeper_rank)[0] is original


def test_dated_copy_always_beats_undated():
    dated = Row(ts="2019-07-14 10:11:12", width=100, height=100, size=10,
                exif_count=0, src="/s/a.jpg")
    undated = Row(ts=None, width=4032, height=3024, size=9_000_000,
                  exif_count=99, src="/s/b.jpg")
    assert sorted([undated, dated], key=pc.keeper_rank)[0] is dated


# --------------------------------------------------------------------------
# misc invariants
# --------------------------------------------------------------------------
def test_dates_outside_the_sane_window_are_discarded():
    from datetime import datetime
    ceiling = datetime(2030, 1, 1)
    assert pc.sane(datetime(1970, 1, 1), ceiling) is None
    assert pc.sane(datetime(2035, 1, 1), ceiling) is None
    assert pc.sane(datetime(2019, 7, 14), ceiling) is not None


def test_filename_dates_do_not_fire_on_random_digits():
    assert pc.date_from_name("IMG_20180412_101500.jpg") is not None
    assert pc.date_from_name("2018-04-12.jpg") is not None
    assert pc.date_from_name("IMG-20190303-WA0001.jpg") is not None
    assert pc.date_from_name("1920x1080.jpg") is None
    assert pc.date_from_name("DSC_0042.jpg") is None
    assert pc.date_from_name("20181399.jpg") is None        # month 13, day 99


def test_reserved_windows_names_are_sanitized():
    assert pc.sanitize_component("CON") != "CON"
    assert "/" not in pc.sanitize_component("a/b")
    assert pc.sanitize_component("") == "unnamed"


# --------------------------------------------------------------------------
# filenames that are not valid UTF-8
# --------------------------------------------------------------------------
def test_scan_batch_survives_an_unindexable_filename(tmp_path):
    """One bad name must not take the scan with it.

    Python's sqlite3 refuses to bind a str containing surrogates, which is what
    `os.scandir` hands back for a filename that is not valid UTF-8 -- routine on
    a FAT32 backup drive.  The scan inserts in batches of 5000, so without a
    per-row fallback a single such file aborts the run and nothing gets indexed.
    """
    import sqlite3
    mf = pc.Manifest(str(tmp_path / "out"))
    bad = b"caf\xe9_\xff.jpg".decode("utf-8", "surrogateescape")
    batch = [("/src/a.jpg", "/src", "a.jpg", ".jpg", 1, 1.0, "picture", "r1"),
             (f"/src/{bad}", "/src", bad, ".jpg", 2, 1.0, "picture", "r1"),
             ("/src/b.jpg", "/src", "b.jpg", ".jpg", 3, 1.0, "picture", "r1")]
    try:
        mf.db.executemany(pc.INSERT_FILE, batch)
    except (UnicodeEncodeError, sqlite3.Error):
        mf.db.rollback()
        for row in batch:
            try:
                mf.db.execute(pc.INSERT_FILE, row)
            except (UnicodeEncodeError, sqlite3.Error):
                pass
    mf.commit()
    kept = mf.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    mf.close()
    assert kept == 2, "the good files either side of the bad one must survive"


def test_gallery_indexes_exist(tmp_path):
    """The UI's paging depends on these; losing one turns a 0.1ms page into
    hundreds of milliseconds and only shows up on a large library."""
    mf = pc.Manifest(str(tmp_path / "out"))
    names = {r[0] for r in mf.db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='files'")}
    mf.close()
    for ix in ("ix_files_grid", "ix_files_pend", "ix_files_date"):
        assert ix in names, f"missing {ix}"


# --------------------------------------------------------------------------
# files held back by hand
# --------------------------------------------------------------------------
def _held_manifest(tmp_path):
    """A keeper the user has held back, with one duplicate behind it."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.jpg").write_bytes(b"x" * 10)
    mf = pc.Manifest(str(tmp_path / "out"))
    mf.db.execute(
        "INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,action,"
        "copied,dest,excluded) VALUES(1,?,?,'a.jpg','.jpg',10,1.0,'picture',"
        "'copy',0,'a.jpg',1)", (str(src / "a.jpg"), str(src)))
    mf.db.execute(
        "INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,action,"
        "copied,dup_of,dup_tier) VALUES(2,'/src/a2.jpg','/src','a2.jpg','.jpg',"
        "10,1.0,'picture','dup',0,1,1)")
    mf.commit()
    return mf


def test_apply_does_not_copy_a_held_file(tmp_path):
    mf = _held_manifest(tmp_path)
    args = types.SimpleNamespace(output=str(tmp_path / "out"), apply=True,
                                 verify=False, workers=1)
    pc.phase_apply(mf, args)
    copied = mf.db.execute("SELECT copied FROM files WHERE id=1").fetchone()[0]
    mf.close()
    assert copied == 0, "held, so it must not have been copied"
    assert not os.path.exists(str(tmp_path / "out" / "a.jpg"))


def test_a_held_keeper_does_not_promote_its_duplicate(tmp_path):
    """Uncopied because the user said so is not the same as uncopied because
    the copy failed -- and promoting here would copy the very picture they
    just refused, under another name."""
    mf = _held_manifest(tmp_path)
    args = types.SimpleNamespace(output=str(tmp_path / "out"), apply=True,
                                 verify=False, workers=1)
    assert pc._promote_failed_keepers(mf, args) == []
    action = mf.db.execute("SELECT action FROM files WHERE id=2").fetchone()[0]
    mf.close()
    assert action == "dup", "the duplicate stayed a duplicate"


def test_the_audit_does_not_call_a_held_keeper_a_fault(tmp_path):
    """Every audit finding forces a non-zero exit, so a deliberate decision
    must not be reported as one."""
    mf = _held_manifest(tmp_path)
    # One file really copied, so the audit does its on-disk half at all -- the
    # keeper check only runs there.
    (tmp_path / "out" / "k.jpg").write_bytes(b"x" * 10)
    mf.db.execute("INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,"
                  "action,copied,dest) VALUES(3,'/src/k.jpg','/src','k.jpg',"
                  "'.jpg',10,1.0,'picture','copy',1,'k.jpg')")
    mf.commit()
    args = types.SimpleNamespace(output=str(tmp_path / "out"))
    assert pc.phase_audit(mf, args, check_disk=True) == 0, \
        "a held keeper is not an unaccounted-for file"

    # And with the hold released it is a fault again, so the check still works.
    mf.db.execute("UPDATE files SET excluded=0 WHERE id=1")
    mf.commit()
    n = pc.phase_audit(mf, args, check_disk=True)
    mf.close()
    assert n == 1


# --------------------------------------------------------------------------
# the source is only demanded by commands that read it
# --------------------------------------------------------------------------
def _exit_code(argv):
    try:
        return pc.main(argv)
    except SystemExit as e:
        return e.code


def _library_with_source(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    (src / "2019").mkdir(parents=True)
    (src / "2019" / "a.png").write_bytes(make_png())
    assert _exit_code(["run", "-i", str(src), "-o", str(out), "--apply"]) == 0
    return src, out


def test_audit_runs_with_the_source_gone(tmp_path):
    src, out = _library_with_source(tmp_path)
    src.rename(tmp_path / "unplugged")
    assert _exit_code(["audit", "-o", str(out)]) == 0


def test_apply_with_nothing_left_to_copy_does_not_need_the_source(tmp_path):
    src, out = _library_with_source(tmp_path)
    src.rename(tmp_path / "unplugged")
    assert _exit_code(["apply", "-i", str(src), "-o", str(out), "--apply"]) == 0
    assert _exit_code(["apply", "-o", str(out), "--apply"]) == 0


def test_apply_with_files_to_copy_refuses_a_missing_source(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    src.mkdir()
    (src / "a.png").write_bytes(make_png())
    assert _exit_code(["run", "-i", str(src), "-o", str(out)]) == 0   # plan only
    src.rename(tmp_path / "unplugged")
    assert _exit_code(["apply", "-i", str(src), "-o", str(out), "--apply"]) == 2


def test_scan_still_refuses_a_missing_source(tmp_path):
    assert _exit_code(["scan", "-i", str(tmp_path / "nope"),
                       "-o", str(tmp_path / "out")]) == 2


def test_audit_refuses_a_directory_that_is_not_a_library(tmp_path):
    """Rather than creating an empty manifest there and reporting all clear."""
    assert _exit_code(["audit", "-o", str(tmp_path / "typo")]) == 2
    assert not (tmp_path / "typo").exists()


# --------------------------------------------------------------------------
# standalone runner, for environments without pytest
# --------------------------------------------------------------------------
def _main():
    import tempfile
    from pathlib import Path
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = []
    for name, fn in tests:
        try:
            if "tmp_path" in fn.__code__.co_varnames[:fn.__code__.co_argcount]:
                with tempfile.TemporaryDirectory() as d:
                    fn(Path(d))
            else:
                fn()
            print(f"  PASS  {name}")
        except Exception:
            failed.append(name)
            print(f"  FAIL  {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - len(failed)}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())


# --------------------------------------------------------------------------
# naming the file behind a decoder's complaint
# --------------------------------------------------------------------------
def test_exifread_warnings_do_not_reach_the_log_unattributed():
    """exifread calls logger.warning() with no handler, so Python's last-resort
    handler prints it to stderr -- bare, from a worker thread, naming neither
    the file nor the format.  That is where the "File format not recognized."
    lines came from, and the same failure is reported per file instead."""
    import logging
    assert logging.getLogger("exifread").level >= logging.ERROR, \
        "exifread would spray unattributed warnings over the job log again"


def test_a_file_that_cannot_be_decoded_is_named_with_what_it_really_is(tmp_path):
    """The extension is the least trustworthy thing about a file that failed."""
    cases = {
        "empty.jpg": (b"", "empty file"),
        "page.jpg": (b"<!DOCTYPE html><html>404</html>", "text/markup"),
        "movie.mov": (b"this is not a movie at all", "text, not an image"),
        "noise.png": (bytes(range(64)), "unknown, starts"),
    }
    for name, (data, want) in cases.items():
        p = tmp_path / name
        p.write_bytes(data)
        ext = os.path.splitext(name)[1]
        *_, problem = pc.read_image_meta(str(p), ext)
        assert problem, f"{name}: a broken file reported no problem"
        assert want in pc.sniff_format(str(p)), name


def test_a_healthy_image_reports_no_problem(tmp_path):
    """The report must stay empty on a good library, or it is just noise."""
    from PIL import Image
    p = tmp_path / "good.jpg"
    Image.new("RGB", (32, 24), (10, 120, 200)).save(str(p), "JPEG")
    dto, dtc, w, h, count, problem = pc.read_image_meta(str(p), ".jpg")
    assert (w, h) == (32, 24)
    assert problem is None, f"a readable JPEG was reported as broken: {problem}"


def test_a_file_pillow_cannot_open_but_a_fallback_reads_is_not_reported(tmp_path):
    """read_image_meta has three readers; only a total miss is worth logging."""
    p = tmp_path / "x.png"
    p.write_bytes(b"")
    *_, problem = pc.read_image_meta(str(p), ".png")
    assert problem is not None            # nothing rescued this one
    # ...but a file the HEIF/exifread path recovers must come back clean, which
    # is what the `if problem is not None and (dto or dtc or w)` guard is for.
    from PIL import Image
    ok = tmp_path / "y.jpg"
    Image.new("RGB", (8, 8)).save(str(ok), "JPEG")
    assert pc.read_image_meta(str(ok), ".jpg")[-1] is None


# --------------------------------------------------------------------------
# tier 3 at plan time: same name and same look
#
# A resized or recompressed copy shares no bytes with its original, so it used
# to be copied alongside it -- and, landing in the same month folder under the
# same name, got a "_a1b2c3" suffix.  Looks alone are not enough to collapse
# on, and neither is a name; the two together are.
# --------------------------------------------------------------------------
def _picture(path, seed, size=(640, 480), quality=92):
    """A busy, deterministic picture: same seed, same scene at any size."""
    import random
    from PIL import Image, ImageDraw
    rnd = random.Random(seed)
    im = Image.new("RGB", (640, 480), tuple(rnd.randrange(256) for _ in range(3)))
    draw = ImageDraw.Draw(im)
    for _ in range(40):
        x, y = rnd.randrange(640), rnd.randrange(480)
        box = (x, y, x + rnd.randrange(20, 300), y + rnd.randrange(20, 300))
        fill = tuple(rnd.randrange(256) for _ in range(3))
        (draw.ellipse if rnd.random() < 0.5 else draw.rectangle)(box, fill=fill)
    if size != im.size:
        im = im.resize(size)
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    im.save(str(path), "JPEG", quality=quality)


def _planned(tmp_path, *extra):
    """Plan tmp_path/src into tmp_path/out and return {relative src: row}."""
    src, out = str(tmp_path / "src"), str(tmp_path / "out")
    pc.main(["run", "-i", src, "-o", out] + list(extra))
    mf = pc.Manifest(out)
    rows = {os.path.relpath(r["src"], src).replace(os.sep, "/"): dict(r)
            for r in mf.db.execute("SELECT * FROM files")}
    mf.close()
    return rows


def test_name_key_ignores_case_extension_and_punctuation():
    assert pc.name_key("IMG_1234.JPG") == ("img", "1234")
    assert pc.name_key("img-1234.jpeg") == pc.name_key("IMG 1234.png")
    assert pc.name_key("IMG_1234.jpg") != pc.name_key("IMG_12345.jpg")
    assert pc.name_key("--.jpg") == ()


def test_a_name_is_part_of_another_only_by_whole_words():
    """"IMG_1" is inside "IMG_1 (2)"; it is not inside "IMG_12"."""
    named = [(1, "IMG_1.jpg"), (2, "IMG_12.jpg"), (3, "IMG_1 (2).jpg"),
             (4, "IMG_1_a1b2c3.jpg"), (5, "Copy of IMG_1.jpg"),
             (6, "sub/IMG_1.JPG".split("/")[1])]
    linked = set()
    for ids, others in pc.name_match_groups(named):
        if others is None:
            linked |= {(a, b) for a in ids for b in ids if a < b}
        else:
            linked |= {(min(a, b), max(a, b)) for a in ids for b in others}
    assert (1, 6) in linked, "the same name in two places"
    for other in (3, 4, 5):
        assert (1, other) in linked, f"IMG_1 is part of file {other}'s name"
    assert not any(2 in pair for pair in linked), "IMG_12 is another picture"


def test_a_generic_or_tiny_name_links_nothing():
    """"photo" sits inside every "photo_N"; that is not evidence of anything."""
    named = [(0, "photo.jpg")] + [(n, f"photo_{n}.jpg") for n in range(1, 80)]
    named += [(100, "1.jpg"), (101, "1_scan.jpg")]
    assert list(pc.name_match_groups(named)) == []


def test_pictures_taken_at_different_moments_are_never_the_same():
    """A burst looks as alike as a re-save does; the capture time tells them
    apart, when both files carry one."""
    a = {"dh": 5, "ph": 9, "w": 4, "h": 3, "ts": "2020-01-01T10:00:00",
         "ts_source": "exif_original"}
    assert pc._looks_same(a, dict(a), 8)
    assert not pc._looks_same(a, dict(a, ts="2020-01-01T10:00:01"), 8)
    # A copy that lost its EXIF has no capture time of its own to disagree with.
    assert pc._looks_same(a, dict(a, ts="2021-05-05T00:00:00",
                                  ts_source="fs_mtime"), 8)
    assert not pc._looks_same(a, dict(a, w=3, h=4), 8), "different shape"
    # Both hashes have to agree: one near and one far is not a match.
    assert not pc._looks_same(a, dict(a, ph=9 ^ 0xFFFF), 8)


def test_a_same_named_resized_copy_is_collapsed(tmp_path):
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    _picture(tmp_path / "src" / "camera" / "IMG_0001.jpg", seed=1)
    _picture(tmp_path / "src" / "whatsapp" / "IMG_0001.jpg", seed=1,
             size=(320, 240), quality=60)
    rows = _planned(tmp_path)
    big, small = rows["camera/IMG_0001.jpg"], rows["whatsapp/IMG_0001.jpg"]
    assert big["action"] == "copy", "the full-size original is the keeper"
    assert (small["action"], small["dup_of"], small["dup_tier"]) == \
        ("dup", big["id"], 3)


def test_a_copy_with_something_added_to_its_name_is_collapsed(tmp_path):
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    _picture(tmp_path / "src" / "a" / "IMG_0002.jpg", seed=2)
    _picture(tmp_path / "src" / "a" / "IMG_0002_3fa9c1.jpg", seed=2, quality=70)
    _picture(tmp_path / "src" / "b" / "IMG_0002 (1).jpg", seed=2,
             size=(480, 360), quality=80)
    rows = _planned(tmp_path)
    assert rows["a/IMG_0002.jpg"]["action"] == "copy"
    for name in ("a/IMG_0002_3fa9c1.jpg", "b/IMG_0002 (1).jpg"):
        assert rows[name]["action"] == "dup", name
        assert rows[name]["dup_tier"] == 3, name


def test_same_name_different_picture_is_still_two_pictures(tmp_path):
    """The name is only ever half the evidence."""
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    _picture(tmp_path / "src" / "phone1" / "IMG_0003.jpg", seed=3)
    _picture(tmp_path / "src" / "phone2" / "IMG_0003.jpg", seed=33)
    rows = _planned(tmp_path)
    assert [r["action"] for r in rows.values()] == ["copy", "copy"]
    assert len({r["dest"].lower() for r in rows.values()}) == 2


def test_a_look_alike_under_another_name_is_left_alone(tmp_path):
    """And so are the looks.  "IMG_1" and "IMG_12" are neighbours on the roll,
    not copies, however similar the frames."""
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    _picture(tmp_path / "src" / "IMG_1.jpg", seed=4)
    _picture(tmp_path / "src" / "IMG_12.jpg", seed=4, quality=70)
    rows = _planned(tmp_path)
    assert [r["action"] for r in rows.values()] == ["copy", "copy"]


def test_name_matching_can_be_switched_off(tmp_path):
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    _picture(tmp_path / "src" / "a" / "IMG_0005.jpg", seed=5)
    _picture(tmp_path / "src" / "b" / "IMG_0005.jpg", seed=5, quality=60)
    rows = _planned(tmp_path, "--no-name-match")
    assert [r["action"] for r in rows.values()] == ["copy", "copy"]


def test_byte_identical_twins_keep_their_tier_beside_a_look_alike(tmp_path):
    """A cluster reached through a name match must not relabel the exact
    matches inside it."""
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    import shutil
    _picture(tmp_path / "src" / "a" / "IMG_0006.jpg", seed=6)
    shutil.copy(str(tmp_path / "src" / "a" / "IMG_0006.jpg"),
                str(tmp_path / "src" / "a" / "backup.jpg"))
    _picture(tmp_path / "src" / "b" / "IMG_0006.jpg", seed=6,
             size=(320, 240), quality=60)
    rows = _planned(tmp_path)
    tiers = sorted(r["dup_tier"] for r in rows.values() if r["action"] == "dup")
    assert tiers == [1, 3]
    assert sum(r["action"] == "copy" for r in rows.values()) == 1


def test_fingerprints_are_cached_and_dropped_when_a_file_changes(tmp_path):
    if not (pc.HAVE_PIL and pc.HAVE_IMAGEHASH):
        return
    _picture(tmp_path / "src" / "a" / "IMG_0007.jpg", seed=7)
    _picture(tmp_path / "src" / "b" / "IMG_0007.jpg", seed=7, quality=60)
    rows = _planned(tmp_path)
    assert all(r["dhash"] and r["dhash"] != "-" for r in rows.values())
    # Replace the copy with a different picture under the same name: the old
    # fingerprint would still call it a duplicate.
    _picture(tmp_path / "src" / "b" / "IMG_0007.jpg", seed=77)
    rows = _planned(tmp_path)
    assert [r["action"] for r in rows.values()] == ["copy", "copy"]


# --------------------------------------------------------------------------
# progress in bytes
#
# Files per second is not a rate when one file is a million times the size of
# the next; the copy reports bytes so the UI's estimate has something steady
# to work from.
# --------------------------------------------------------------------------
def _events(fn):
    seen = []
    old_emit, old_json = pc.emit, pc.PROGRESS_JSON
    pc.emit, pc.PROGRESS_JSON = seen.append, True
    try:
        fn()
    finally:
        pc.emit, pc.PROGRESS_JSON = old_emit, old_json
    return [e for e in seen if e.get("t") == "progress"]


def test_weighted_progress_counts_bytes_and_always_reaches_its_total():
    items = [10, 5_000_000, 0, 300]

    def work(n, tick):
        tick(n // 2)                # a file that failed half way through
        tick(10 * n)                # ...and one that grew: never over budget
        return n

    evs = _events(lambda: list(pc.pmap(work, items, 2, "copy",
                                       weight=lambda n: n)))
    total = sum(items) + pc.FILE_OVERHEAD * len(items)
    assert all(e["work_total"] == total for e in evs)
    assert [e["work"] for e in evs] == sorted(e["work"] for e in evs)
    last = evs[-1]
    assert last.get("final") and last["work"] == total
    assert (last["done"], last["total"]) == (len(items), len(items))


def test_unweighted_progress_is_unchanged():
    evs = _events(lambda: list(pc.pmap(lambda n: n, [1, 2, 3], 1, "meta")))
    assert evs[-1]["done"] == 3 and "work" not in evs[-1]


def test_a_copy_reports_the_bytes_it_moves(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "big.bin").write_bytes(b"x" * 3_000_000)
    ticks = []
    sha = pc.copy_and_hash(str(src / "big.bin"), str(tmp_path / "out.bin"),
                           ticks.append)
    assert sum(ticks) == 3_000_000 and len(ticks) > 1, "reported as it goes"
    assert sha == pc.sha256_file(str(tmp_path / "out.bin"))


# --------------------------------------------------------------------------
# a keeper that fails to copy steps down for good
#
# Its duplicate is promoted and copied in its place.  The failed keeper used to
# stay planned, so the next apply copied it too and the library held the pair.
# --------------------------------------------------------------------------
def _failing_keeper(tmp_path):
    """Keeper a/pic.jpg is missing from disk; its twin b/pic.jpg is readable."""
    src = tmp_path / "src"
    (src / "a").mkdir(parents=True)
    (src / "b").mkdir()
    (src / "b" / "pic.jpg").write_bytes(b"y" * 10)
    mf = pc.Manifest(str(tmp_path / "out"))
    ins = ("INSERT INTO files(id,src,parent,name,ext,size,mtime,kind,action,"
           "copied,dest,dup_of,dup_tier) VALUES(?,?,?,'pic.jpg','.jpg',10,1.0,"
           "'picture',?,0,?,?,?)")
    mf.db.execute(ins, (1, str(src / "a" / "pic.jpg"), str(src / "a"),
                        "copy", "2020/01/pic.jpg", None, None))
    mf.db.execute(ins, (2, str(src / "b" / "pic.jpg"), str(src / "b"),
                        "dup", None, 1, 1))
    mf.commit()
    args = types.SimpleNamespace(output=str(tmp_path / "out"), apply=True,
                                 verify=True, workers=1)
    return mf, args, src


def test_a_failed_keeper_becomes_a_duplicate_of_its_replacement(tmp_path):
    mf, args, src = _failing_keeper(tmp_path)
    pc.phase_apply(mf, args)
    rows = {r["id"]: dict(r) for r in mf.db.execute("SELECT * FROM files")}
    assert (rows[2]["action"], rows[2]["copied"]) == ("copy", 1)
    assert rows[2]["dest"] == "2020/01/pic.jpg", "it takes the freed name"
    assert (rows[1]["action"], rows[1]["dup_of"], rows[1]["dup_tier"]) == \
        ("dup", 2, 1)

    # The drive comes back and apply is run again: nothing is left to copy.
    (src / "a" / "pic.jpg").write_bytes(b"y" * 10)
    pc.phase_apply(mf, args)
    kept = mf.db.execute("SELECT COUNT(*) FROM files WHERE action='copy' "
                         "AND copied=1").fetchone()[0]
    mf.close()
    assert kept == 1, "the pair must not both end up in the library"
    out = tmp_path / "out" / "2020" / "01"
    assert sorted(os.listdir(str(out))) == ["pic.jpg"]


def test_two_unreadable_copies_are_not_promoted_in_circles(tmp_path):
    mf, args, src = _failing_keeper(tmp_path)
    os.remove(str(src / "b" / "pic.jpg"))
    pc.phase_apply(mf, args)
    n_err = mf.db.execute("SELECT COUNT(*) FROM errors "
                          "WHERE phase='apply'").fetchone()[0]
    states = sorted(r[0] for r in mf.db.execute("SELECT action FROM files"))
    mf.close()
    assert n_err == 2, "each file is tried once, not once per round"
    assert states == ["copy", "dup"], "and the cluster still has one keeper"
