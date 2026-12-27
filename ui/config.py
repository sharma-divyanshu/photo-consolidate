"""Settings, stored in the platform's config directory.

The UI is a thin front end over two CLIs, so "configuration" is really just the
arguments those CLIs take.  Keeping the names identical to the flags means there
is never a question of which setting maps to which behaviour.
"""
from __future__ import annotations

import json
import os
import sys

APP_NAME = "photo-consolidate"

DEFAULTS = {
    "source_dir": "",
    "output_dir": "",
    "nonphoto_dir": "",
    "review_dir": "",
    "workers": 2,
    "verify": True,
    "deep_pixel": False,
    "live_pairs": True,
    "name_match": True,
    # Off: sort into YYYY/MM.  On: keep the folders files were found in.
    "keep_folders": False,
    "distance": 8,
    "keep_above": 0.60,
    "move_below": 0.10,
    "label_above": 0.20,
    "frames": 3,
    # Import from a phone, camera or card.  device_id is the Windows portable
    # device id; empty means device_path is an ordinary folder (an SD card).
    # device_name is fixed when the device is chosen, and names the Source
    # subfolder, so renaming the phone later does not start a second folder.
    "device_id": "",
    "device_name": "",
    "device_path": "",
    "import_to_source": True,
    "import_to_library": True,
    # The folder inside Source that "Into Source" copies into.  Empty means
    # Source/<device name>/.
    "import_source_dir": "",
    # Off: every file goes straight into that folder, the way Windows Photos
    # copies, so the two can share one folder without doubling up.
    "import_keep_folders": False,
}

# Which settings name a directory, and whether it must already exist.
DIR_KEYS = ("source_dir", "output_dir", "nonphoto_dir", "review_dir")


def config_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    d = os.path.join(base, APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def thumb_dir() -> str:
    d = os.path.join(config_dir(), "thumbs")
    os.makedirs(d, exist_ok=True)
    return d


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(config_path(), encoding="utf-8") as fh:
            stored = json.load(fh)
        if isinstance(stored, dict):
            cfg.update({k: v for k, v in stored.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass                    # missing or corrupt: fall back to defaults
    return cfg


def save(cfg: dict) -> dict:
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in cfg.items() if k in DEFAULTS})
    for k in DIR_KEYS + ("import_source_dir",):
        if merged[k]:
            merged[k] = os.path.abspath(os.path.expanduser(str(merged[k])))
    tmp = config_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, indent=2)
    os.replace(tmp, config_path())
    return merged


# What each action actually touches.  A job is only refused over a directory it
# uses: an unplugged source drive must not stop an audit, a near-duplicate pass
# or a split, none of which read the source at all.
NEEDS_SOURCE = {"scan", "consolidate"}
NEEDS_LIBRARY = {"audit", "near-dupes", "classify"}
CLASSIFIES = {"classify"}


def validate(cfg: dict, action: str | None = None) -> list[str]:
    """Problems with a config, as human-readable sentences.

    With no `action` this checks everything, which is what the Settings page
    wants.  With one, only what that action needs is checked, so a job is never
    refused over a directory it does not use.

    The source/output containment rules are the same ones `validate_roots`
    enforces in photo_consolidate; catching them here means the user finds out
    while typing rather than when a job exits with code 2.
    """
    errs = []
    everything = action is None
    src, out = cfg.get("source_dir", ""), cfg.get("output_dir", "")
    check_source = everything or action in NEEDS_SOURCE or (
        action == "import" and cfg.get("import_to_source"))

    if action == "import":
        if not cfg.get("device_path"):
            errs.append("Choose a device in Settings first.")
        elif not cfg.get("device_id") and not os.path.isdir(cfg["device_path"]):
            errs.append(f"Device folder does not exist: {cfg['device_path']}")
        if not (cfg.get("import_to_source") or cfg.get("import_to_library")):
            errs.append("Tick Into Source, Into library, or both.")
        sub = cfg.get("import_source_dir")
        if cfg.get("import_to_source") and sub and src:
            s = os.path.normcase(os.path.realpath(src))
            t = os.path.normcase(os.path.realpath(sub))
            if not t.startswith(s + os.sep):
                errs.append(f"The import folder must be inside Source: {sub}")

    if check_source:
        if not src:
            errs.append("Source directory is required.")
        elif not os.path.isdir(src):
            errs.append(f"Source directory does not exist: {src}")
    if not out:
        errs.append("Output directory is required.")
    elif action in NEEDS_LIBRARY and not os.path.isdir(out):
        errs.append(f"Output directory does not exist: {out} "
                    f"(run Dedup & consolidate first)")

    if check_source and src and out:
        try:
            s = os.path.normcase(os.path.realpath(src))
            o = os.path.normcase(os.path.realpath(out))
            if s == o:
                errs.append("Source and output are the same directory.")
            elif o.startswith(s + os.sep):
                errs.append("Output is inside source. Choose a separate "
                            "destination, ideally on a different drive.")
            elif s.startswith(o + os.sep):
                errs.append("Source is inside output.")
        except OSError as e:
            errs.append(f"Could not resolve those paths: {e}")

    if not (everything or action in CLASSIFIES):
        return errs

    # The classifier moves out of the library, so its targets must not be in it.
    for key, label in (("nonphoto_dir", "Non-photo"), ("review_dir", "Review")):
        d = cfg.get(key, "")
        if d and out:
            try:
                dd = os.path.normcase(os.path.realpath(d))
                oo = os.path.normcase(os.path.realpath(out))
                if dd == oo or dd.startswith(oo + os.sep):
                    errs.append(f"{label} directory is inside the output "
                                f"library; files moved there would be found "
                                f"and re-classified on the next run.")
            except OSError:
                pass
    if (cfg.get("nonphoto_dir") and cfg.get("review_dir")
            and os.path.normcase(cfg["nonphoto_dir"])
            == os.path.normcase(cfg["review_dir"])):
        errs.append("Non-photo and review directories must differ.")

    if not 0 <= cfg.get("move_below", 0) <= cfg.get("keep_above", 1) <= 1:
        errs.append("Need 0 <= move-below <= keep-above <= 1.")
    return errs


def roots(cfg: dict) -> list[str]:
    """Every directory the UI is allowed to read files from."""
    out = []
    for k in DIR_KEYS:
        v = cfg.get(k)
        if v and os.path.isdir(v):
            try:
                out.append(os.path.realpath(v))
            except OSError:
                pass
    return out
