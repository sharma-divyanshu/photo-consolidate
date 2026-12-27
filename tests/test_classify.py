"""Tests for the non-photo classifier's decision rule.

These cover the logic that decides a file's fate, not the model itself -- they
run without torch, transformers or a model download.  The rule is what matters
for false tags: the old code took an argmax over four prompts with no floor and
no margin, so any image had to be assigned to one of them.
"""
import os
import sys
import traceback
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import clean_library as cl  # noqa: E402


class Args:
    keep_above = 0.60
    move_below = 0.10
    label_above = 0.20


def score(photo_p, nonphoto):
    """Build a probability vector and run it through the real grouping code."""
    fake = types.SimpleNamespace(
        groups=["photo"] * len(cl.PHOTO_PROMPTS)
        + [v for v, ps in cl.NONPHOTO_PROMPTS.items() for _ in ps])
    probs = [photo_p / len(cl.PHOTO_PROMPTS)] * len(cl.PHOTO_PROMPTS)
    for verdict, prompts in cl.NONPHOTO_PROMPTS.items():
        share = nonphoto.get(verdict, 0.0) / len(prompts)
        probs += [share] * len(prompts)
    return cl.Classifier.score(fake, probs)


# --------------------------------------------------------------------------
# the decision rule
# --------------------------------------------------------------------------
def test_a_confident_photograph_is_kept():
    assert cl.decide(*score(0.85, {"memes": 0.15}), Args()).verdict == cl.VERDICT_KEEP


def test_a_confident_screenshot_is_moved():
    v = cl.decide(*score(0.01, {"screenshots": 0.99}), Args())
    assert v.verdict == cl.VERDICT_MOVE and v.label == "screenshots"


def test_a_near_tie_goes_to_review_not_to_the_bin():
    """The failure the old argmax produced: 0.31 document vs 0.30 photograph
    moved a real photograph out of the library."""
    v = cl.decide(*score(0.30, {"documents": 0.31, "memes": 0.39}), Args())
    assert v.verdict == cl.VERDICT_REVIEW


def test_just_under_the_keep_line_is_reviewed_not_moved():
    assert cl.decide(*score(0.59, {"memes": 0.41}), Args()).verdict == cl.VERDICT_REVIEW


def test_low_photo_score_but_no_confident_class_is_reviewed():
    """Not a photograph, but the model cannot say what it is -- a human should
    look rather than have it filed under a guess."""
    spread = {k: 0.95 / len(cl.NONPHOTO_PROMPTS) for k in cl.NONPHOTO_PROMPTS}
    v = cl.decide(*score(0.05, spread), Args())
    assert v.verdict == cl.VERDICT_REVIEW


def test_thresholds_are_honoured():
    loose = Args()
    loose.move_below = 0.50
    assert cl.decide(*score(0.30, {"memes": 0.70}), loose).verdict == cl.VERDICT_MOVE
    assert cl.decide(*score(0.30, {"memes": 0.70}), Args()).verdict == cl.VERDICT_REVIEW


# --------------------------------------------------------------------------
# prompt balance -- the structural source of false non-photo calls
# --------------------------------------------------------------------------
def test_photo_prompts_are_not_outnumbered():
    """One photo prompt against three non-photo prompts tilts the softmax
    against photographs before any image is seen."""
    n_non = sum(len(p) for p in cl.NONPHOTO_PROMPTS.values())
    assert len(cl.PHOTO_PROMPTS) >= n_non / 2


def test_every_nonphoto_verdict_is_a_usable_folder_name():
    for verdict in cl.NONPHOTO_PROMPTS:
        assert verdict == cl.sanitize_component(verdict)
        assert verdict and "/" not in verdict and "\\" not in verdict


def test_scores_sum_to_one():
    p_photo, _, _ = score(0.4, {"memes": 0.35, "screenshots": 0.25})
    assert abs(p_photo - 0.4) < 1e-9


# --------------------------------------------------------------------------
# destinations
# --------------------------------------------------------------------------
def test_destination_puts_files_under_their_verdict():
    d = cl.destination("/out", "screenshots", "DCIM/a.png", "/src/DCIM/a.png")
    assert d == os.path.join("/out", "screenshots", "DCIM/a.png")


def test_destination_does_not_overwrite_an_existing_file(tmp_path):
    """shutil.move overwrites silently on POSIX; a collision must not lose one."""
    target = tmp_path / "memes" / "a.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"first")
    d = cl.destination(str(tmp_path), "memes", "a.png", "/src/other/a.png")
    assert d != str(target)
    assert d.endswith(".png")


# --------------------------------------------------------------------------
# camera fast path
# --------------------------------------------------------------------------
def test_camera_tags_cover_the_common_makers():
    for tag in ("Make", "Model", "FNumber", "ExposureTime", "FocalLength",
                "ISOSpeedRatings", "GPSInfo", "LensModel"):
        assert tag in cl.CAMERA_TAGS


def test_exif_check_is_safe_on_a_non_image(tmp_path):
    p = tmp_path / "notes.txt"
    p.write_text("hello")
    assert cl.camera_exif_tag(str(p)) is None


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
# attributing a decoder's complaints to the file that caused them
# --------------------------------------------------------------------------
def test_stderr_written_from_c_is_captured_and_partitioned_per_file(tmp_path):
    """OpenCV and libjpeg report a bad file by writing to fd 2 directly.

    Python never sees an exception, so without the tap the log fills with bare
    "File format not recognized." lines naming neither file nor format.  Each
    drain must return only what arrived since the last one, or the message
    would be pinned on whichever file came next.
    """
    from photo_consolidate import StderrTap
    with StderrTap() as tap:
        os.write(2, b"File format not recognized.\n")     # as a C library does
        first = tap.drain()
        os.write(2, b"Invalid data\nmoov atom not found\n")
        second = tap.drain()
        third = tap.drain()
    assert first == ["File format not recognized."]
    assert second == ["Invalid data", "moov atom not found"]
    assert third == [], "a quiet file inherited the previous file's noise"


def test_the_tap_restores_stderr_even_when_the_body_raises():
    """A leaked fd 2 would silence every later error in the process."""
    from photo_consolidate import StderrTap
    before = os.dup(2)
    try:
        try:
            with StderrTap():
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        os.write(2, b"")            # fd 2 is still a real, writable descriptor
    finally:
        os.close(before)


def test_the_tap_is_off_by_request_so_tqdm_keeps_its_bar():
    """Without --progress-json the progress bar is tqdm, which owns stderr."""
    from photo_consolidate import StderrTap
    with StderrTap(enabled=False) as tap:
        os.write(2, b"")
        assert tap.drain() == []


def test_sniff_format_names_what_a_file_really_is(tmp_path):
    """The extension is the least trustworthy thing about a file that failed."""
    from photo_consolidate import sniff_format
    cases = [
        ("a.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF", "JPEG"),
        ("b.png", b"\x89PNG\r\n\x1a\n\x00\x00", "PNG"),
        ("c.mov", b"\x00\x00\x00\x20ftypqt   \x00\x00", "ISO-BMFF brand qt"),
        ("d.heic", b"\x00\x00\x00\x18ftypheic\x00\x00", "ISO-BMFF brand heic"),
        ("e.avi", b"RIFF\x00\x00\x00\x00AVI ", "RIFF (AVI/WebP)"),
    ]
    for name, data, want in cases:
        p = tmp_path / name
        p.write_bytes(data)
        assert sniff_format(str(p)) == want, name

    empty = tmp_path / "f.jpg"
    empty.write_bytes(b"")
    assert sniff_format(str(empty)) == "empty file"
    assert sniff_format(str(tmp_path / "gone.jpg")).startswith("unreadable:")


# --------------------------------------------------------------------------
# batching and decoding
#
# These cover the machinery that feeds the model, which is where the run used
# to spend its time: one image per forward pass, decoded at full resolution on
# the same thread that was waiting for the GPU.
# --------------------------------------------------------------------------
def test_imap_bounded_keeps_input_order_under_concurrency():
    import random
    import time

    def slow(n):
        time.sleep(random.random() / 500)   # finish out of order on purpose
        return n * n

    items = list(range(200))
    assert list(cl.imap_bounded(slow, items, jobs=8, ahead=16)) == [n * n for n in items]


def test_imap_bounded_matches_a_plain_map_when_serial():
    assert list(cl.imap_bounded(str, range(20), jobs=1, ahead=4)) == list(map(str, range(20)))


def test_imap_bounded_never_holds_more_than_the_window():
    import threading
    live, peak, lock = 0, 0, threading.Lock()

    def work(n):
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        try:
            return n
        finally:
            with lock:
                live -= 1

    # The window is what keeps a library's worth of decoded images out of RAM,
    # so it is the property worth pinning down, not an implementation detail.
    list(cl.imap_bounded(work, range(500), jobs=4, ahead=8))
    assert peak <= 8


def test_shrink_lands_the_short_edge_on_the_crop_and_keeps_the_aspect():
    from PIL import Image
    out = cl.shrink(Image.new("RGB", (4000, 3000)), 224)
    assert min(out.size) == 224
    assert abs(out.size[0] / out.size[1] - 4000 / 3000) < 0.01


def test_shrink_leaves_an_image_that_is_already_small_alone():
    from PIL import Image
    small = Image.new("RGB", (100, 80))
    assert cl.shrink(small, 224) is small


def test_a_video_whose_frames_all_read_as_nonphoto_is_moved():
    scores = [score(0.05, {"screenshots": 0.80})] * 3
    assert cl.fold_video(scores, Args()).verdict == cl.VERDICT_MOVE


def test_one_photographic_frame_saves_the_whole_video():
    scores = [score(0.05, {"screenshots": 0.80}),
              score(0.05, {"screenshots": 0.80}),
              score(0.90, {"screenshots": 0.05})]
    assert cl.fold_video(scores, Args()).verdict == cl.VERDICT_KEEP


def test_disagreeing_frames_go_to_review():
    scores = [score(0.05, {"screenshots": 0.80}), score(0.30, {"memes": 0.10})]
    assert cl.fold_video(scores, Args()).verdict == cl.VERDICT_REVIEW


def test_a_video_that_would_not_decode_is_left_alone():
    v = cl.fold_video([], Args())
    assert v.verdict == cl.VERDICT_KEEP and "no frames" in v.reason


# --------------------------------------------------------------------------
# cancelling
#
# Cancel is the dangerous button: by the time it is pressed the run has already
# moved files, so what matters is not that it stops but that it stops having
# written down what it did.
# --------------------------------------------------------------------------
def test_the_stopper_asks_first_and_insists_second():
    import signal
    with cl.Stopper() as stop:
        assert not stop.stopped
        stop._hit(signal.SIGTERM, None)
        assert stop.stopped                   # first: finish the batch in hand
        try:
            stop._hit(signal.SIGTERM, None)   # second: the user means now
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("a second signal should not be absorbed")


def test_the_stopper_puts_the_previous_handlers_back():
    import signal
    before = signal.getsignal(signal.SIGTERM)
    with cl.Stopper():
        assert signal.getsignal(signal.SIGTERM) is not before
    assert signal.getsignal(signal.SIGTERM) is before


def test_state_rows_span_runs_so_a_resumed_report_is_whole(tmp_path):
    """The report is rewritten each run; only the database remembers the rest.

    Without this a cancelled run that moved files, resumed, leaves a CSV that
    silently omits every file the first run moved.
    """
    db = str(tmp_path / "state.sqlite")
    first = cl.State(db)
    first.record("/lib/a.jpg", 1, 1.0,
                 cl.Verdict(cl.VERDICT_MOVE, "memes", 0.02, 0.9, "why", "/non/a.jpg"),
                 applied=True, key="k")
    first.commit()
    first.close()

    second = cl.State(db)                      # a later run, as after a cancel
    second.record("/lib/b.jpg", 2, 2.0,
                  cl.Verdict(cl.VERDICT_REVIEW, "charts", 0.30, 0.4, "unsure"),
                  applied=True, key="k")
    second.commit()
    rows = second.rows()
    second.close()

    assert {r[4] for r in rows} == {"/lib/a.jpg", "/lib/b.jpg"}
    moved = next(r for r in rows if r[4] == "/lib/a.jpg")
    assert moved[0] == cl.VERDICT_MOVE and moved[5] == "/non/a.jpg"
    # Same shape as the rows built in the loop, or the CSV writer would differ.
    assert all(len(r) == 8 for r in rows)
    assert all(r[7] == 0 for r in rows)
    assert float(moved[2]) == 0.02


def test_a_kept_file_records_an_empty_destination_not_a_null(tmp_path):
    """csv would write the string 'None' for a NULL, in the column a user reads
    to find where a file went."""
    st = cl.State(str(tmp_path / "s.sqlite"))
    st.record("/lib/c.jpg", 1, 1.0, cl.Verdict(cl.VERDICT_KEEP, "", 0.9, 0.0, "kept"),
              applied=True, key="k")
    st.commit()
    assert st.rows()[0][5] == ""
    st.close()


def test_imap_bounded_does_not_wait_for_queued_work_when_abandoned():
    """Cancelling must not then block on a window's worth of queued decodes."""
    import time
    started = []

    def slow(n):
        started.append(n)
        time.sleep(0.4)
        return n

    gen = cl.imap_bounded(slow, range(200), jobs=2, ahead=64)
    next(gen)
    t0 = time.time()
    gen.close()                      # what breaking out of the loop does
    assert time.time() - t0 < 2.0
    assert len(started) < 200        # the rest were dropped, not run


# --------------------------------------------------------------------------
# the model's input, and what a file's own name says
# --------------------------------------------------------------------------
def _fake_clf(crop_size=None, size=None):
    ip = types.SimpleNamespace(crop_size=crop_size, size=size)
    return types.SimpleNamespace(proc=types.SimpleNamespace(image_processor=ip))


def test_the_default_model_is_siglip_2():
    assert cl.PLAN_DEFAULTS["model"] == "google/siglip2-so400m-patch14-384"


def test_the_crop_is_read_from_every_shape_of_size_the_processors_use():
    """Falling back to 224 for a 384-pixel model would quietly feed it
    upscaled thumbnails, and nothing would fail."""
    obj = types.SimpleNamespace(height=384, width=384, shortest_edge=None)
    crop = cl.Classifier._crop_size
    assert crop(_fake_clf(size={"height": 384, "width": 384})) == 384
    assert crop(_fake_clf(size=obj)) == 384
    assert crop(_fake_clf(crop_size={"height": 224, "width": 224},
                          size={"shortest_edge": 256})) == 224
    assert crop(_fake_clf()) == 224


def test_siglip_text_is_padded_and_lowercased_the_way_it_was_trained():
    texts, kw = cl.text_inputs("siglip", ["A QR code"])
    assert texts == ["a qr code"]
    assert kw["padding"] == "max_length" and kw["max_length"] == 64
    texts, kw = cl.text_inputs("clip", ["A QR code"])
    assert texts == ["A QR code"] and kw == {"padding": True}


def test_a_file_named_screenshot_is_reviewed_when_the_model_would_keep_it():
    for name in ("Screenshot_20240101_1200.jpg", "Screenshot 2024.png",
                 "Screen Shot 2019-01-01 at 10.00.png", "screenshot.png"):
        kept = cl.Verdict(cl.VERDICT_KEEP, "memes", 0.95, 0.03, "photo score")
        v = cl.heed_name(os.path.join("lib", "2024", name), kept)
        assert (v.verdict, v.label) == (cl.VERDICT_REVIEW, "screenshots"), name
        assert v.p_photo == 0.95 and "name" in v.reason


def test_the_name_rule_only_ever_overrules_a_keep():
    moved = cl.Verdict(cl.VERDICT_MOVE, "memes", 0.01, 0.9, "r")
    assert cl.heed_name("Screenshot_1.png", moved).verdict == cl.VERDICT_MOVE
    assert cl.heed_name("Screenshot_1.png", moved).label == "memes"
    for name in ("IMG-20240101-WA0001.jpg", "my screenshot.jpg",
                 os.path.join("Screenshots", "a.jpg")):
        kept = cl.Verdict(cl.VERDICT_KEEP, "", 0.95, 0.0, "r")
        assert cl.heed_name(name, kept).verdict == cl.VERDICT_KEEP, name


def test_a_run_applies_the_name_rule(tmp_path, monkeypatch):
    from PIL import Image
    lib = tmp_path / "lib"
    lib.mkdir()
    for n in ("Screenshot_1.png", "IMG_1.png"):
        Image.new("RGB", (32, 32)).save(lib / n)

    class Sure:
        """A model that calls everything a photograph."""
        crop = 32

        def __init__(self, *a):
            pass

        def probs(self, images):
            return [None] * len(images)

        def score(self, _p):
            return 0.99, "memes", 0.01

    monkeypatch.setattr(cl, "Classifier", Sure)
    assert cl.main(["-i", str(lib), "--nonphoto-dir", str(tmp_path / "np"),
                    "--review-dir", str(tmp_path / "rv"), "--apply"]) == 0
    assert (lib / "IMG_1.png").exists()
    assert (tmp_path / "rv" / "screenshots" / "Screenshot_1.png").exists()


# --------------------------------------------------------------------------
# the plan
#
# A dry run records its decisions so the confirmed run can move files instead of
# asking the model the same question twice.  The danger in that is acting on a
# stale answer, so most of what is pinned here is when a plan stops counting.
# --------------------------------------------------------------------------
def test_the_plan_key_moves_when_the_question_does():
    base = dict(cl.PLAN_DEFAULTS)
    same = cl.plan_key(base)
    assert cl.plan_key(dict(base)) == same, "the key must be stable"
    for field, value in [("keep_above", 0.7), ("move_below", 0.2),
                         ("label_above", 0.3), ("frames", 5),
                         ("model", "openai/clip-vit-large-patch14")]:
        assert cl.plan_key({**base, field: value}) != same, \
            f"changing {field} must invalidate the plan"


def test_the_plan_key_ignores_things_that_cannot_change_a_verdict():
    base = dict(cl.PLAN_DEFAULTS)
    for field, value in [("batch", 128), ("jobs", 1), ("apply", True),
                         ("device", "cpu"), ("input", "/somewhere/else")]:
        assert cl.plan_key({**base, field: value}) == cl.plan_key(base), \
            f"{field} does not change a decision and must not discard a plan"


def test_the_plan_key_falls_back_to_the_defaults():
    """The UI holds thresholds but never a model name; both sides must agree."""
    ui_side = {"keep_above": 0.60, "move_below": 0.10, "label_above": 0.20,
               "frames": 3}
    assert cl.plan_key(ui_side) == cl.plan_key(dict(cl.PLAN_DEFAULTS))


def test_the_plan_key_survives_thresholds_arriving_as_strings():
    """A config round-tripped through JSON can hand back '0.6' for 0.60."""
    loose = {**cl.PLAN_DEFAULTS, "keep_above": "0.60", "frames": "3"}
    assert cl.plan_key(loose) == cl.plan_key(dict(cl.PLAN_DEFAULTS))


def _plan_state(tmp_path, key="k"):
    st = cl.State(str(tmp_path / "s.sqlite"))
    st.record("/lib/a.jpg", 10, 1.0,
              cl.Verdict(cl.VERDICT_MOVE, "memes", 0.02, 0.9, "why"),
              applied=False, key=key)
    st.commit()
    return st


def test_a_planned_file_is_not_treated_as_already_done(tmp_path):
    """The bug this guards: if `done` counted unapplied rows, the confirmed run
    would skip every planned file and move nothing at all."""
    st = _plan_state(tmp_path)
    assert st.done() == {}, "an unapplied decision is work still owed"
    assert "/lib/a.jpg" in st.plan("k")
    st.close()


def test_a_plan_made_under_other_settings_is_not_offered(tmp_path):
    st = _plan_state(tmp_path, key="old")
    assert st.plan("new") == {}
    assert st.stale_plans("new") == 1
    assert st.stale_plans("old") == 0
    st.close()


def test_rescan_throws_the_plan_away_but_keeps_what_was_done(tmp_path):
    st = _plan_state(tmp_path)
    st.record("/lib/done.jpg", 5, 2.0,
              cl.Verdict(cl.VERDICT_KEEP, "", 0.9, 0.0, "kept"),
              applied=True, key="k")
    st.commit()
    st.forget_plans()
    assert st.plan("k") == {}, "the plan should be gone"
    assert "/lib/done.jpg" in st.done(), "applied work must survive --rescan"
    st.close()


def test_an_unapplied_decision_stays_out_of_the_report(tmp_path):
    """It names a destination the file is not at yet."""
    st = _plan_state(tmp_path)
    assert st.rows() == []
    st.close()


def test_an_old_database_gains_the_plan_columns(tmp_path):
    """Rows written before plans existed were all acted on, so they must come
    back as applied -- otherwise an upgrade would re-move files."""
    import sqlite3
    p = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(p)
    db.executescript(
        "CREATE TABLE seen(src TEXT PRIMARY KEY,size INTEGER,mtime REAL,"
        "verdict TEXT,label TEXT,p_photo REAL,p_label REAL,reason TEXT,"
        "moved_to TEXT);")
    db.execute("INSERT INTO seen VALUES(?,?,?,?,?,?,?,?,?)",
               ("/lib/legacy.jpg", 1, 1.0, "move", "memes", 0.0, 0.9, "r", "/n/a"))
    db.commit()
    db.close()

    st = cl.State(p)
    assert "/lib/legacy.jpg" in st.done(), "a legacy row must count as done"
    assert st.plan("k") == {}
    assert len(st.rows()) == 1, "a legacy row belongs in the report"
    st.close()


# --------------------------------------------------------------------------
# files held back by hand
# --------------------------------------------------------------------------
def _lib(tmp_path, names=("a.jpg", "b.jpg", "c.jpg")):
    """A library of real files, and the argv that sifts it."""
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)          # called again to rebuild the same argv
    for n in names:
        (lib / n).write_bytes(b"x" * 10)
    return str(lib), [
        "-i", str(lib), "--nonphoto-dir", str(tmp_path / "non"),
        "--report-dir", str(tmp_path / "rep"),
    ]


def _plan(tmp_path, lib, verdict=cl.VERDICT_MOVE):
    """Record an unapplied decision for every file, as a dry run would."""
    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    args = cl.build_parser().parse_args(_lib(tmp_path)[1])
    key = cl.plan_key(vars(args))
    for n in sorted(os.listdir(lib)):
        p = os.path.join(lib, n)
        s = os.stat(p)
        st.record(p, s.st_size, s.st_mtime,
                  cl.Verdict(verdict, "memes", 0.05, 0.9, "r"), False, key)
    st.commit()
    st.close()
    return key


def _hold(tmp_path, *names):
    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    for n in names:
        st.db.execute("UPDATE seen SET excluded=1 WHERE src LIKE ?", (f"%{n}",))
    st.commit()
    st.close()


def test_a_held_file_is_not_moved_and_stays_held(tmp_path):
    lib, argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    _hold(tmp_path, "a.jpg")

    assert cl.main(argv + ["--apply-only"]) == 0
    assert os.path.exists(os.path.join(lib, "a.jpg")), "held, so still there"
    assert not os.path.exists(os.path.join(lib, "b.jpg")), "the rest moved"

    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    row = st.db.execute("SELECT applied, excluded FROM seen "
                        "WHERE src LIKE '%a.jpg'").fetchone()
    st.close()
    assert (row["applied"], row["excluded"]) == (0, 1)


def test_a_held_file_is_never_sent_to_the_model(tmp_path):
    """Not even after the question changes.

    An edited threshold is a new plan key, so the stored decision stops being
    reusable -- and a held file that fell through to the model there would be
    re-decided and moved by the next apply.
    """
    lib, argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    _hold(tmp_path, "a.jpg")

    built = []
    real = cl.Classifier
    cl.Classifier = lambda *a, **k: built.append(a) or real(*a, **k)
    try:
        # --dry-scan stops before the model either way; what is asserted is the
        # split, which has already happened by then.
        assert cl.main(argv + ["--move-below", "0.3", "--dry-scan"]) == 0
    finally:
        cl.Classifier = real
    assert built == [], "the model was loaded for files nothing will act on"

    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    assert st.db.execute("SELECT excluded FROM seen WHERE src LIKE '%a.jpg'"
                         ).fetchone()[0] == 1
    st.close()


def test_rescan_forgets_the_plan_but_not_what_you_said(tmp_path):
    """--rescan means "ask the model again", and the model never decided this."""
    lib, _argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    _hold(tmp_path, "a.jpg")
    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    st.forget_plans()
    rows = st.db.execute("SELECT src, excluded FROM seen").fetchall()
    st.close()
    assert len(rows) == 1 and rows[0]["excluded"] == 1


def test_recording_a_decision_does_not_release_a_held_file(tmp_path):
    """The upsert leaves `excluded` out on purpose; adding it there would
    quietly release every file the user ever held back."""
    lib, _argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    _hold(tmp_path, "a.jpg")
    src = os.path.join(lib, "a.jpg")

    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    st.record(src, 1, 1.0, cl.Verdict(cl.VERDICT_MOVE, "memes", 0.01, 0.99, "r"),
              True, "another-key")
    st.commit()
    assert st.db.execute("SELECT excluded FROM seen WHERE src=?",
                         (src,)).fetchone()[0] == 1
    st.close()


def test_clear_exclusions_puts_them_all_back(tmp_path):
    lib, _argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    _hold(tmp_path, "a.jpg", "b.jpg")
    st = cl.State(cl.state_path_for(str(tmp_path / "rep")))
    st.clear_exclusions()
    assert st.excluded() == set()
    st.close()


def test_apply_only_carries_out_the_plan_and_classifies_nothing(tmp_path):
    lib, argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    # One file the plan has never seen: it must survive untouched.
    (tmp_path / "lib" / "d.jpg").write_bytes(b"x" * 10)

    built = []
    real = cl.Classifier
    cl.Classifier = lambda *a, **k: built.append(a) or real(*a, **k)
    try:
        assert cl.main(argv + ["--apply-only"]) == 0
    finally:
        cl.Classifier = real
    assert built == [], "apply-only must not load a model"
    assert os.path.exists(os.path.join(lib, "d.jpg")), "undecided, so left alone"
    assert not os.path.exists(os.path.join(lib, "a.jpg")), "decided, so moved"


def test_apply_only_with_nothing_on_file_still_succeeds(tmp_path):
    _, argv = _lib(tmp_path)
    assert cl.main(argv + ["--apply-only"]) == 0


def test_the_report_names_the_files_it_will_never_move(tmp_path):
    """A report that listed a held file as a pending move would promise
    something that is never going to happen."""
    import csv
    lib, argv = _lib(tmp_path)
    _plan(tmp_path, lib)
    _hold(tmp_path, "a.jpg")
    assert cl.main(argv + ["--apply-only"]) == 0

    with open(os.path.join(str(tmp_path / "rep"), "report_nonphoto.csv"),
              encoding="utf-8-sig") as fh:
        rows = {r["source"].rsplit(os.sep, 1)[-1]: r for r in csv.DictReader(fh)}
    assert rows["a.jpg"]["excluded"] == "1"
    assert rows["a.jpg"]["destination"] == "", "nothing is going to happen to it"
    assert rows["b.jpg"]["excluded"] == "0" and rows["b.jpg"]["destination"]


# --------------------------------------------------------------------------
# videos that will not decode
# --------------------------------------------------------------------------
# An audio-only .mp4 -- a voice memo or a podcast filed among the videos -- is
# a valid file with no frame in it.  Nothing errors on one, so a decoder asked
# for a frame can search for it indefinitely, and because the classify pool
# yields in order, one such file stalls every file queued behind it.
import struct  # noqa: E402

import photo_consolidate as pc  # noqa: E402


def _box(kind, payload=b""):
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _hdlr(handler):
    return _box(b"hdlr", b"\0\0\0\0" + b"\0\0\0\0" + handler)


def _mp4(*handlers):
    traks = b"".join(_box(b"trak", _box(b"mdia", _hdlr(h))) for h in handlers)
    return _box(b"ftyp", b"isom" + b"\0" * 8) + _box(b"moov", traks)


def _write(tmp_path, name, blob):
    p = tmp_path / name
    p.write_bytes(blob)
    return str(p)


def test_an_audio_only_mp4_is_known_to_have_no_video_track(tmp_path):
    assert pc.has_video_track(_write(tmp_path, "a.mp4", _mp4(b"soun")),
                              ".mp4") is False


def test_a_real_mp4_is_known_to_have_one(tmp_path):
    assert pc.has_video_track(_write(tmp_path, "v.mp4", _mp4(b"soun", b"vide")),
                              ".mp4") is True


def test_an_unparsable_header_is_undecided_rather_than_rejected(tmp_path):
    """None means "try it".  Guessing False on a header we could not read
    would silently drop videos that decode perfectly well."""
    assert pc.has_video_track(_write(tmp_path, "junk.mp4", b"not an mp4"),
                              ".mp4") is None
    assert pc.has_video_track(_write(tmp_path, "x.mkv", _mp4(b"vide")),
                              ".mkv") is None, "container we do not parse"
    assert pc.has_video_track(str(tmp_path / "gone.mp4"), ".mp4") is None


def test_a_video_less_container_never_reaches_the_decoder(tmp_path, monkeypatch):
    reached = []
    monkeypatch.setattr(cl, "_decode_video_frames",
                        lambda *a, **k: reached.append(1) or [])
    assert cl.video_frames(_write(tmp_path, "a.mp4", _mp4(b"soun"))) == []
    assert reached == [], "the pre-filter answered without decoding"


def test_a_wedged_decoder_is_abandoned_at_the_deadline(tmp_path, monkeypatch):
    """The backstop for every file the pre-filter cannot judge: a container it
    does not parse, or one whose header promises a video track that the
    decoder then cannot produce."""
    import threading
    released = threading.Event()
    monkeypatch.setattr(cl, "_decode_video_frames",
                        lambda *a, **k: released.wait(60))
    path = _write(tmp_path, "v.mp4", _mp4(b"vide"))
    try:
        assert cl.video_frames(path, timeout=0.2) == []
    finally:
        released.set()                     # let the abandoned thread go


def test_a_video_that_decodes_is_untouched_by_the_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "_decode_video_frames", lambda *a, **k: ["f1", "f2"])
    path = _write(tmp_path, "v.mp4", _mp4(b"vide"))
    assert cl.video_frames(path, timeout=30) == ["f1", "f2"]


def test_an_undecodable_video_is_kept_not_moved(tmp_path, monkeypatch):
    """Whatever the guards decide, the file stays put -- the classifier must
    never move a file it was unable to look at."""
    monkeypatch.setattr(cl, "_decode_video_frames", lambda *a, **k: [])
    path = _write(tmp_path, "a.mp4", _mp4(b"soun"))
    v = cl.decide_video(types.SimpleNamespace(crop=0), path,
                        types.SimpleNamespace(frames=3))
    assert v.verdict == cl.VERDICT_KEEP
