#!/usr/bin/env python3
"""
clean_library.py - sift memes, screenshots and documents out of a photo library.

Three outcomes per file:

    confident photograph  -> left exactly where it is
    confident non-photo   -> --nonphoto-dir/<verdict>/<original relative path>
    anything in between   -> --review-dir/<best guess>/<original relative path>

The review directory exists because a classifier that is forced to choose will
mis-file real photographs.  Everything it is not sure about goes there, sorted
by its best guess, so it can be skimmed a class at a time and dragged wherever
it actually belongs.

Dry-run is the default; `--apply` is required before a single file moves.
Every decision -- including the keeps -- is written to report_nonphoto.csv with
the probabilities behind it, so a wrong call can be found after the fact.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import itertools
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime

import photo_consolidate as pc
from photo_consolidate import (  # reuse, don't re-derive
    PICTURE_EXTS, VIDEO_EXTS, JUNK_NAMES, StderrTap, emit, hash6, lp, log,
    progress, sanitize_component, sniff_format, walk_tree,
    VIDEO_DECODE_TIMEOUT, call_with_timeout, has_video_track,
)

try:                                  # same optional-dep contract as pc
    from PIL import Image
except Exception:                     # the walk and the reports still work
    Image = None

VERSION = "1.2.0"

# Seconds one file may spend being decoded before the classify step says its
# name out loud.  Long enough that no ordinary photo or short clip qualifies.
STALL_AFTER = 20.0

# --------------------------------------------------------------------------
# what the model is asked
#
# The photo side is deliberately as populous as the non-photo side.  Scoring one
# "a real photograph" prompt against three non-photo prompts biases the softmax
# against photographs structurally, before a single image is seen -- that single
# asymmetry was the largest source of false non-photo calls.
# --------------------------------------------------------------------------
PHOTO_PROMPTS = (
    "a photograph of a person",
    "a candid snapshot of people at an event",
    "a selfie taken with a phone camera",
    "a landscape photograph",
    "a photograph of an animal or a pet",
    "a photograph of food on a plate",
    "a photograph of a building or a street",
    "a photograph taken outdoors in daylight",
    "a photograph taken at night",
    "a blurry amateur snapshot",
    "a close-up photograph of an object",
    "a photograph of a child playing",
    "a photograph of a vehicle",
    "a holiday or travel photograph",
)

# verdict -> prompts.  The verdict also names the destination subfolder.
NONPHOTO_PROMPTS = {
    "screenshots": (
        "a screenshot of a phone app",
        "a screenshot of a computer desktop",
        "a screenshot of a chat conversation",
        "a screenshot of a web page",
    ),
    "memes": (
        "an internet meme with caption text",
        "a funny image macro with bold white text",
    ),
    "documents": (
        "a scanned text document",
        "a photograph of a page of printed text",
        "a form, certificate or contract",
    ),
    "receipts": (
        "a receipt or an invoice",
        "a bank statement or a bill",
    ),
    "charts": (
        "a chart, a graph or a diagram",
        "an infographic with statistics",
    ),
    "artwork": (
        "a cartoon or a comic strip",
        "a digital illustration or a drawing",
    ),
    "products": (
        "a product photo from a shopping website",
        "an advertisement banner",
    ),
    "maps": ("a map or a navigation screenshot",),
    "codes": ("a QR code or a barcode",),
    "posters": ("a poster or a flyer with large text",),
}

# Prompt ensembling: averaging a label's embedding over several phrasings is the
# standard remedy for CLIP's sensitivity to wording, and it costs nothing at
# inference because the text tower runs exactly once per run.
TEMPLATES = ("{}", "{}.", "an image of {}", "a picture showing {}")

# EXIF tags only a camera writes.  Their presence ends the question: keep.
CAMERA_TAGS = {
    "Make", "Model", "LensModel", "LensMake", "FNumber", "ExposureTime",
    "ISOSpeedRatings", "PhotographicSensitivity", "FocalLength",
    "FocalLengthIn35mmFilm", "ApertureValue", "ShutterSpeedValue",
    "ExposureProgram", "MeteringMode", "Flash", "GPSInfo",
}

VERDICT_KEEP, VERDICT_REVIEW, VERDICT_MOVE = "keep", "review", "move"

# What phones and computers call a screenshot.  Anchored to the start: a name
# somebody typed can mention a screenshot without being one.
SCREENSHOT_NAME = re.compile(r"screen[ _-]?shot", re.IGNORECASE)

# --------------------------------------------------------------------------
# the plan
#
# A dry run and the --apply run that follows it used to be two full passes over
# the library: the dry run recorded nothing, so the model scored every file
# twice to reach the same answer.  The dry run now writes its decisions down as
# an unapplied plan, and the apply run spends its time moving files rather than
# re-deriving what to move.
#
# What makes that safe is knowing when a plan no longer applies.  Two things can
# stale it: the file changed (caught per file, by size and mtime), or the
# question changed -- a threshold, the frame count, the model, the prompts.  The
# second is what the key below is for.  A plan written under a different key is
# not reused, so nothing can be moved on the strength of an answer to a
# question the user has since edited.
# --------------------------------------------------------------------------
STATE_NAME = ".photo_classify.sqlite"

PLAN_DEFAULTS = {
    "model": "google/siglip2-so400m-patch14-384",
    "frames": 3,
    "keep_above": 0.60,
    "move_below": 0.10,
    "label_above": 0.20,
}


def plan_key(settings):
    """Fingerprint of everything that would change a verdict.

    Takes a plain mapping rather than a parsed argv so that the UI can ask the
    same question of a config dict without building an argument namespace.
    """
    g = lambda k: settings.get(k, PLAN_DEFAULTS[k])          # noqa: E731
    payload = {
        "model": str(g("model")),
        "frames": int(g("frames")),
        "keep_above": float(g("keep_above")),
        "move_below": float(g("move_below")),
        "label_above": float(g("label_above")),
        "photo": list(PHOTO_PROMPTS),
        "nonphoto": {k: list(v) for k, v in NONPHOTO_PROMPTS.items()},
        "templates": list(TEMPLATES),
        "name_rule": SCREENSHOT_NAME.pattern,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def report_dir_for(report_dir, nonphoto_dir=None, review_dir=None):
    """Where the report and the resume database live.

    Never defaulted into the library being sifted -- that directory is the one
    thing this tool is meant to leave alone.
    """
    return os.path.abspath(report_dir or nonphoto_dir or review_dir or os.getcwd())


def state_path_for(report_dir, nonphoto_dir=None, review_dir=None):
    return os.path.join(report_dir_for(report_dir, nonphoto_dir, review_dir),
                        STATE_NAME)


# --------------------------------------------------------------------------
# state (so an interrupted run over a large library resumes)
# --------------------------------------------------------------------------
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS seen(
    src       TEXT PRIMARY KEY,
    size      INTEGER,
    mtime     REAL,
    verdict   TEXT,
    label     TEXT,
    p_photo   REAL,
    p_label   REAL,
    reason    TEXT,
    moved_to  TEXT,
    applied   INTEGER NOT NULL DEFAULT 1,
    plan_key  TEXT,
    excluded  INTEGER NOT NULL DEFAULT 0
);
"""

# Columns added after the first release.  A database written by an older version
# holds only decisions that were acted on, which is what the default says.
MIGRATIONS = (("applied", "INTEGER NOT NULL DEFAULT 1"), ("plan_key", "TEXT"),
              ("excluded", "INTEGER NOT NULL DEFAULT 0"))


class State:
    def __init__(self, path):
        os.makedirs(lp(os.path.dirname(path) or "."), exist_ok=True)
        self.db = sqlite3.connect(lp(path), timeout=60)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(seen)")}
        for name, decl in MIGRATIONS:
            if name not in have:
                self.db.execute(f"ALTER TABLE seen ADD COLUMN {name} {decl}")
        self.db.commit()

    def done(self):
        """Files already acted on, which this run must not touch again.

        Only applied rows count.  A planned-but-unapplied decision is the whole
        point of the plan and must still be carried out, so skipping it here
        would mean a confirmed run that quietly moved nothing.
        """
        return {r["src"]: (r["size"], r["mtime"]) for r in self.db.execute(
            "SELECT src,size,mtime FROM seen WHERE applied=1")}

    def plan(self, key):
        """Decisions from a dry run that are still worth reusing -> {src: row}.

        Scoped to one plan key, so a threshold the user has edited since simply
        yields nothing here and the files are scored again.
        """
        return {r["src"]: r for r in self.db.execute(
            "SELECT * FROM seen WHERE applied=0 AND plan_key=?", (key,))}

    def excluded(self):
        """Files the user has held back by hand -> {src}.

        Not scoped to a plan key: an exclusion answers "do not move this",
        which a later edit to a threshold does not un-say.
        """
        return {r["src"] for r in self.db.execute(
            "SELECT src FROM seen WHERE excluded=1")}

    def stale_plans(self, key):
        """Unapplied decisions made under a different question.

        Counted separately from plan(), which only ever returns the usable
        ones -- without this the run could not tell "no plan" from "a plan you
        have since invalidated", and only the second is worth explaining.
        """
        return self.db.execute(
            "SELECT COUNT(*) FROM seen WHERE applied=0 AND "
            "(plan_key IS NULL OR plan_key<>?)", (key,)).fetchone()[0]

    def forget_plans(self):
        """Drop every unapplied decision -- what --rescan means for a plan.

        Held files are kept: --rescan means "ask the model again", and the
        model was never what decided those.
        """
        self.db.execute("DELETE FROM seen WHERE applied=0 AND excluded=0")
        self.db.commit()

    def clear_exclusions(self):
        """Release every held file, so the next run decides them normally."""
        self.db.execute("UPDATE seen SET excluded=0 WHERE excluded=1")
        self.db.commit()

    def rows(self):
        """Every decision ever recorded here, shaped like a report row.

        The report is rewritten from scratch each run, so on its own it only
        ever describes the files that run happened to look at -- resume or
        cancel once and the CSV quietly stops covering the files it already
        moved.  The database is the thing that spans runs, so the report is
        drawn from it whenever there is one.

        Unapplied rows are left out: they describe what a plan intends to do,
        and a report that listed them would name destinations that do not exist.
        A held file is the exception -- nothing will ever happen to it, so the
        report can say so now rather than promise it again every run.
        """
        return [(r["verdict"], r["label"], f"{r['p_photo']:.4f}",
                 f"{r['p_label']:.4f}", r["src"],
                 "" if r["excluded"] else (r["moved_to"] or ""),
                 r["reason"], r["excluded"]) for r in self.db.execute(
                     "SELECT verdict,label,p_photo,p_label,src,moved_to,reason,"
                     "excluded FROM seen WHERE applied=1 OR excluded=1")]

    def record(self, src, size, mtime, v, applied, key):
        # `excluded` is deliberately absent from both halves of this statement.
        # Leaving it out of the INSERT list is what makes DO UPDATE preserve it,
        # so a file the user held back stays held through every re-classify.
        # Adding it here would silently release every exclusion in the database.
        # (The `excluded.` prefixes below are SQLite's upsert pseudo-table, not
        # that column -- an unfortunate but harmless collision.)
        self.db.execute(
            "INSERT INTO seen(src,size,mtime,verdict,label,p_photo,p_label,"
            "reason,moved_to,applied,plan_key) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(src) DO UPDATE SET size=excluded.size,"
            "mtime=excluded.mtime,verdict=excluded.verdict,label=excluded.label,"
            "p_photo=excluded.p_photo,p_label=excluded.p_label,"
            "reason=excluded.reason,moved_to=excluded.moved_to,"
            "applied=excluded.applied,plan_key=excluded.plan_key",
            (src, size, mtime, v.verdict, v.label, v.p_photo, v.p_label,
             v.reason, v.moved_to, 1 if applied else 0, key))

    def commit(self):
        self.db.commit()

    def close(self):
        try:
            self.db.commit()
        finally:
            self.db.close()


class Stopper:
    """Turn a cancel signal into a flag the classify loop can honour.

    Killing this run outright is the one thing that must not happen, because by
    then it has already moved files: the report is written at the end and the
    resume database commits a batch at a time, so a signal that lands on the
    spot leaves files moved with no record anywhere that they were.  Stopping at
    the next batch boundary instead costs a second and leaves a cancelled run
    indistinguishable from a finished one -- report written, every decision
    recorded, resumable.

    Signal it twice and it gets out of the way, on the assumption that the
    second one means now.
    """
    # SIGBREAK is the Windows half: TerminateProcess cannot be caught, so the UI
    # sends CTRL_BREAK_EVENT there and Python delivers it as this.
    NAMES = ("SIGINT", "SIGTERM", "SIGBREAK")

    def __init__(self):
        self.stopped = False
        self._prev = {}

    def __enter__(self):
        for name in self.NAMES:
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                self._prev[sig] = signal.signal(sig, self._hit)
            except (ValueError, OSError):
                pass          # not the main thread, or not a signal this OS has
        return self

    def _hit(self, signum, frame):
        if self.stopped:
            raise KeyboardInterrupt
        self.stopped = True
        log("[cancel] stopping after the batch in hand; the report and the "
            "resume database will be written (signal again to stop now)")

    def __exit__(self, *exc):
        for sig, prev in self._prev.items():
            try:
                signal.signal(sig, prev)
            except Exception:
                pass
        return False


class Verdict:
    __slots__ = ("verdict", "label", "p_photo", "p_label", "reason", "moved_to")

    def __init__(self, verdict, label="", p_photo=0.0, p_label=0.0,
                 reason="", moved_to=""):
        self.verdict, self.label = verdict, label
        self.p_photo, self.p_label = p_photo, p_label
        self.reason, self.moved_to = reason, moved_to


# --------------------------------------------------------------------------
# fast path: camera metadata
# --------------------------------------------------------------------------
def camera_exif_tag(path):
    """Name of a camera-only EXIF tag present in the file, or None.

    A meme that happens to carry EXIF is kept, and that is the right way round:
    the cost of keeping a meme is a meme in the library, the cost of moving a
    photograph is a photograph the owner has to go find.
    """
    try:
        from PIL import Image, ExifTags
        with Image.open(lp(path)) as img:
            ex = img.getexif()
            if not ex:
                return None
            names = {ExifTags.TAGS.get(k, str(k)) for k in ex.keys()}
            try:
                names |= {ExifTags.TAGS.get(k, str(k))
                          for k in ex.get_ifd(0x8769).keys()}
            except Exception:
                pass
            hit = names & CAMERA_TAGS
            return sorted(hit)[0] if hit else None
    except Exception:
        return None


# --------------------------------------------------------------------------
# the model
# --------------------------------------------------------------------------
def text_inputs(model_type, prompts):
    """-> (prompts, tokenizer keywords) the way this kind of model expects.

    SigLIP was trained on lower-case text padded to a fixed 64 tokens.  Give it
    anything else and it still answers, only worse, with no error to say so.
    """
    if model_type.startswith("siglip"):
        return ([p.lower() for p in prompts],
                {"padding": "max_length", "max_length": 64, "truncation": True})
    return list(prompts), {"padding": True}


class Classifier:
    def __init__(self, model_id, device=None, batch=32):
        import torch
        from transformers import AutoModel, AutoProcessor
        self.torch = torch
        self.device = device or self._pick_device(torch)
        # Half precision on an accelerator: this is inference-only here and the
        # verdict only has to survive a softmax against 30-odd prompts, which
        # fp16 does with room to spare.  It roughly halves both the memory
        # traffic and the time.  CPU stays fp32 -- fp16 on CPU is slower.
        self.dtype = (torch.float16 if self.device in ("cuda", "mps")
                      else torch.float32)
        if self.device == "cuda":
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.benchmark = True
        log(f"[model] loading {model_id} on {self.device} ({self.dtype})".replace(
            "torch.", ""))
        if not self._is_downloaded(model_id):
            log("[model] not on this computer yet, downloading it first "
                "(about 4.2 GB for the default model, once only)")
        self.model = (AutoModel.from_pretrained(model_id)
                      .to(self.device, dtype=self.dtype).eval())
        self.model.requires_grad_(False)
        # The torchvision image processor is several times quicker than the
        # PIL/numpy one.  How you ask for it has changed twice: `backend=` in
        # transformers 5, `use_fast=` in 4.x, and neither in the oldest.  Ask in
        # that order and take whatever answers -- if torchvision is not
        # installed, transformers falls back on its own and this still works.
        for kw in ({"backend": "torchvision"}, {"use_fast": True}, {}):
            try:
                self.proc = AutoProcessor.from_pretrained(model_id, **kw)
                break
            except (TypeError, ValueError):
                continue
        self.batch = batch
        self.crop = self._crop_size()

        self.labels = [("photo", p) for p in PHOTO_PROMPTS]
        for verdict, prompts in NONPHOTO_PROMPTS.items():
            self.labels += [(verdict, p) for p in prompts]
        self.groups = [g for g, _ in self.labels]
        self._encode_text()

    @staticmethod
    def _is_downloaded(model_id):
        """False only when it is certain the weights have yet to be fetched."""
        if os.path.isdir(model_id):
            return True
        try:
            from huggingface_hub import try_to_load_from_cache
            return any(isinstance(try_to_load_from_cache(model_id, f), str)
                       for f in ("model.safetensors", "pytorch_model.bin",
                                 "model.safetensors.index.json"))
        except Exception:
            return True

    @staticmethod
    def _features(out):
        """Projected embeddings, whichever transformers version is installed.

        4.x returns a bare tensor from get_text_features/get_image_features;
        5.x returns a BaseModelOutputWithPooling whose `pooler_output` holds
        the same projected vectors.
        """
        if hasattr(out, "pooler_output"):
            return out.pooler_output
        for name in ("text_embeds", "image_embeds", "last_hidden_state"):
            if hasattr(out, name):
                return getattr(out, name)
        return out

    def _crop_size(self):
        """The square the processor will hand the model, e.g. 224.

        Decoding and resizing in the worker threads is only safe if we know how
        small we are allowed to go; guess conservatively if the processor keeps
        its size somewhere this does not know about.
        """
        ip = getattr(self.proc, "image_processor", self.proc)
        for attr in ("crop_size", "size"):
            v = getattr(ip, attr, None)
            # A dict in transformers 4, an object with the same names in 5.
            get = (v.get if isinstance(v, dict)
                   else lambda k, v=v: getattr(v, k, None))
            if v is not None and not isinstance(v, int):
                v = get("shortest_edge") or get("height") or get("width")
            if isinstance(v, int) and v > 0:
                return v
        return 224

    @staticmethod
    def _pick_device(torch):
        if torch.cuda.is_available():
            return "cuda"
        # Apple silicon: without this the run silently falls back to CPU.
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        return "cpu"

    def _encode_text(self):
        """Encode every prompt once, ensembled over templates.

        The original re-ran the text tower for every single image, which is the
        same work repeated tens of thousands of times.
        """
        torch = self.torch
        kind = self.model.config.model_type
        feats = []
        with torch.inference_mode():
            for _, prompt in self.labels:
                variants = [t.format(prompt) for t in TEMPLATES]
                texts, kw = text_inputs(kind, variants)
                ids = self.proc.tokenizer(texts, return_tensors="pt", **kw)
                inp = {k: ids[k].to(self.device)
                       for k in ("input_ids", "attention_mask") if k in ids}
                if kind.startswith("siglip"):
                    # Trained without a mask: the padding is part of the input.
                    inp.pop("attention_mask", None)
                f = self._features(self.model.get_text_features(**inp)).float()
                f = f / f.norm(dim=-1, keepdim=True)
                f = f.mean(dim=0)
                feats.append(f / f.norm())
        # Averaged in fp32 -- a mean over templates is the one place where the
        # narrower range would show -- then stored in the model's dtype so the
        # per-batch matmul below needs no cast.
        self.text_features = torch.stack(feats).to(self.dtype)
        self.scale = self.model.logit_scale.float().exp().item()

    def probs(self, images):
        """-> list of per-label probability vectors, one per image."""
        torch = self.torch
        out = []
        for i in range(0, len(images), self.batch):
            chunk = images[i:i + self.batch]
            px = self.proc(images=chunk, return_tensors="pt")["pixel_values"]
            px = px.to(self.device, dtype=self.dtype, non_blocking=True)
            with torch.inference_mode():
                f = self._features(self.model.get_image_features(pixel_values=px))
                f = f / f.norm(dim=-1, keepdim=True)
                logits = self.scale * f @ self.text_features.T
                # softmax in fp32: the logits span ~100 once the learned scale
                # is applied, which fp16 exponentiates straight to inf.
                out.extend(logits.float().softmax(dim=-1).cpu().tolist())
        return out

    def score(self, probs):
        """-> (p_photo, best_nonphoto_verdict, p_best)"""
        by_group = {}
        for g, p in zip(self.groups, probs):
            by_group[g] = by_group.get(g, 0.0) + p
        p_photo = by_group.pop("photo", 0.0)
        label, p_label = max(by_group.items(), key=lambda kv: kv[1])
        return p_photo, label, p_label


def decide(p_photo, label, p_label, args):
    """Turn scores into one of keep / review / move.

    Only a file the model is confident is *not* a photograph moves on its own.
    Everything ambiguous goes to review rather than being forced into a bucket,
    because an argmax with no floor is exactly how a dim photograph of a
    whiteboard ends up filed as a scanned document.
    """
    if p_photo >= args.keep_above:
        return Verdict(VERDICT_KEEP, label, p_photo, p_label,
                       f"photo score {p_photo:.2f} >= {args.keep_above}")
    if p_photo < args.move_below and p_label >= args.label_above:
        return Verdict(VERDICT_MOVE, label, p_photo, p_label,
                       f"photo score {p_photo:.2f} < {args.move_below} and "
                       f"{label} {p_label:.2f} >= {args.label_above}")
    return Verdict(VERDICT_REVIEW, label, p_photo, p_label,
                   f"photo score {p_photo:.2f} is between {args.move_below} "
                   f"and {args.keep_above}")


def heed_name(path, v):
    """Send a file named like a screenshot to review if the model would keep it.

    Every model tried keeps about one in eight of them: a screenshot of a photo
    or a paused video looks like a photograph, because most of it is one.  The
    name settles what the pixels cannot.  Review rather than move, since it may
    still be a picture worth keeping.
    """
    if v.verdict != VERDICT_KEEP or not SCREENSHOT_NAME.match(
            os.path.basename(path)):
        return v
    return Verdict(VERDICT_REVIEW, "screenshots", v.p_photo, v.p_label,
                   f"named like a screenshot, though {v.reason}")


# --------------------------------------------------------------------------
# reading files
#
# The model only ever sees a `crop`-pixel square, so a 48-megapixel JPEG that is
# decoded in full and then thrown away is the single most expensive thing this
# script used to do -- more expensive, per file, than the forward pass itself.
# Both helpers here exist to get the pixels down to that square as early as
# possible, and off the thread that drives the GPU.
# --------------------------------------------------------------------------
def shrink(im, crop):
    """Downscale so the shortest edge is `crop`, the way the processor would.

    Shortest-edge is what CLIP's processor does next, and SigLIP's squashes to
    a square from there, so doing it here changes the tensor by rounding only -- and does it in a worker
    thread, on an image that is already a fraction of its original size.
    """
    w, h = im.size
    if min(w, h) <= crop:
        return im
    scale = crop / float(min(w, h))
    return im.resize((max(crop, round(w * scale)), max(crop, round(h * scale))),
                     Image.BICUBIC)


def load_image(path, crop):
    """Decode one still, never much larger than the model's input.

    Drafting at twice the crop rather than at the crop itself leaves the
    bicubic step a real image to work from: measured against a full-resolution
    decode it halves the drift in the photograph score, and costs nothing --
    the DCT scales are powers of two, so on most files it lands on the same one.
    """
    with Image.open(lp(path)) as im:
        # JPEG can be decoded straight out of the DCT at 1/2, 1/4 or 1/8 scale.
        # On a phone-sized photo that is a quarter of the pixels for free; on
        # every other format draft() is a documented no-op.
        try:
            im.draft("RGB", (crop * 2, crop * 2))
        except Exception:
            pass
        return shrink(im, crop).convert("RGB")


# --------------------------------------------------------------------------
# video
# --------------------------------------------------------------------------
def video_frames(path, n=3, crop=0, timeout=VIDEO_DECODE_TIMEOUT):
    """Sample n frames spread through a video, as PIL images.

    Two guards sit in front of the decoder, because a video that will not
    decode must cost this run a bounded amount of time rather than all of it:
    the pool yields in order, so one thread parked inside OpenCV stalls every
    file behind it and the run never ends.

      * A container that says outright it has no video track never reaches the
        decoder.  An audio-only .mp4 is the common case -- a podcast or a voice
        memo filed among the videos -- and it is valid, so nothing errors; the
        decoder simply searches for a frame that was never there.
      * Everything else runs under a deadline.  What blocks is a C call that
        holds no GIL and takes no signal, so the only way out is to stop
        waiting: the thread is abandoned and the file is reported undecodable.
    """
    import cv2
    if has_video_track(path, os.path.splitext(path)[1].lower()) is False:
        return []
    ok, frames = call_with_timeout(
        lambda: _decode_video_frames(cv2, path, n, crop), timeout, [])
    if not ok:
        log(f"[classify] gave up decoding {os.path.basename(path)} after "
            f"{timeout:.0f}s; left in place")
        return []
    return frames or []


def _decode_video_frames(cv2, path, n, crop):
    """The decode itself.  Runs on a thread that may be abandoned mid-call."""
    cap = cv2.VideoCapture(str(path))
    frames = []
    try:
        if not cap.isOpened():
            return frames
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        # Frame counts are unreliable on VFR MP4 and on MKV; timestamps are not.
        duration_ms = (total / fps * 1000.0) if (total > 0 and fps > 0) else 0
        for frac in [(i + 1) / (n + 1) for i in range(n)]:
            if duration_ms > 0:
                cap.set(cv2.CAP_PROP_POS_MSEC, duration_ms * frac)
            elif total > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * frac))
            else:
                pass                      # sequential read; take what comes
            ok, frame = cap.read()
            if ok and frame is not None:
                im = Image.fromarray(frame[:, :, ::-1])             # BGR -> RGB
                frames.append(shrink(im, crop) if crop else im)
    except Exception:
        pass
    finally:
        cap.release()                     # the old code leaked this on an
    return frames                         # early return and ran out of handles


def decide_video(clf, path, args):
    """Convenience wrapper: sample, score and fold one video on its own."""
    frames = video_frames(path, args.frames, getattr(clf, "crop", 0))
    if not frames:
        return Verdict(VERDICT_KEEP, "", 0.0, 0.0, "no frames could be decoded")
    return fold_video([clf.score(p) for p in clf.probs(frames)], args)


def fold_video(scores, args):
    """Fold per-frame (p_photo, label, p_label) scores into one verdict.

    Split out from the sampling so that the frames of many videos can ride in
    the same GPU batch as the stills around them.
    """
    if not scores:
        return Verdict(VERDICT_KEEP, "", 0.0, 0.0, "no frames could be decoded")
    verdicts = [decide(*s, args) for s in scores]
    # Unanimity to move.  A home video has dark or blurry frames that CLIP will
    # happily call a screenshot; a majority vote over three frames turns two
    # such frames into a moved holiday video.
    if all(v.verdict == VERDICT_MOVE for v in verdicts):
        worst = min(verdicts, key=lambda v: v.p_label)
        worst.reason = f"all {len(verdicts)} sampled frames agree: {worst.reason}"
        return worst
    if any(v.verdict == VERDICT_KEEP for v in verdicts):
        best = max(verdicts, key=lambda v: v.p_photo)
        best.verdict = VERDICT_KEEP
        best.reason = f"at least one frame reads as a photograph ({best.reason})"
        return best
    mid = max(verdicts, key=lambda v: v.p_photo)
    mid.verdict = VERDICT_REVIEW
    mid.reason = f"frames disagree ({mid.reason})"
    return mid


# --------------------------------------------------------------------------
# feeding the model
# --------------------------------------------------------------------------
class Watchdog:
    """Name the file the classify step is still inside, when it takes too long.

    imap_bounded yields in order, so one video that will not decode stalls the
    whole progress bar with nothing on screen to say which file it is.  One
    ticking thread turns that silence into a name and an elapsed time, and says
    nothing at all about the files that behave.
    """

    def __init__(self, root, after=STALL_AFTER, tick=1.0):
        self.root = root
        self.after = after
        self.tick = tick
        self.lock = threading.Lock()
        # Keyed by a counter rather than by path: the same file submitted twice
        # must not share, and then lose, one entry.
        self.inflight = {}
        self.keys = itertools.count()
        self.done = threading.Event()
        self.thread = None

    def __enter__(self):
        self.thread = threading.Thread(target=self._tick, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join()
        return False

    @contextlib.contextmanager
    def watch(self, path):
        key = next(self.keys)
        started = time.monotonic()
        with self.lock:
            self.inflight[key] = [path, started, self.after]
        try:
            yield
        finally:
            with self.lock:
                entry = self.inflight.pop(key)
            # Only files that were named on the way in get named on the way
            # out; otherwise the stall is reported and never resolved.
            if entry[2] > self.after:
                log(f"[classify] finished {self._rel(path)} after "
                    f"{time.monotonic() - started:.0f}s")

    def _rel(self, path):
        return os.path.relpath(path, self.root)

    def _tick(self):
        while not self.done.wait(self.tick):
            now = time.monotonic()
            with self.lock:
                overdue = [(e[0], now - e[1]) for e in self.inflight.values()
                           if now - e[1] >= e[2]]
                for e in self.inflight.values():
                    if now - e[1] >= e[2]:
                        e[2] += self.after
            for path, elapsed in overdue:
                log(f"[classify] still working on {self._rel(path)} "
                    f"({elapsed:.0f}s)")


def prepare(item, args, crop, dog):
    """Worker side of one file: -> (item, images, verdict).

    Exactly one of `images` and `verdict` is meaningful.  A file the EXIF alone
    settles, or one that will not decode, never reaches the GPU; everything else
    comes back as a small list of already-downscaled frames.

    Runs on a pool thread.  Both of the slow calls inside -- libjpeg and
    OpenCV -- drop the GIL while they work, which is the whole point.
    """
    src, ext, _size, _mtime = item
    with dog.watch(src):
        try:
            if ext in PICTURE_EXTS:
                tag = camera_exif_tag(src)
                if tag:
                    return item, [], Verdict(VERDICT_KEEP, "", 1.0, 0.0,
                                             f"camera EXIF present ({tag})")
                return item, [load_image(src, crop)], None
            return item, video_frames(src, args.frames, crop), None
        except Exception as e:
            return item, [], Verdict(VERDICT_KEEP, "", 0.0, 0.0,
                                     f"unreadable, left in place: "
                                     f"{type(e).__name__}: {e}")


def imap_bounded(fn, items, jobs, ahead):
    """Like ThreadPoolExecutor.map, in order, with at most `ahead` in flight.

    map() would submit all of them, and a library is hundreds of thousands of
    files; the decoded images alone would not fit in memory.  The window keeps
    the pool fed without ever holding more than `ahead` images at once.
    """
    from concurrent.futures import ThreadPoolExecutor
    from collections import deque
    if jobs <= 1:
        for it in items:
            yield fn(it)
        return
    src = iter(items)
    ex = ThreadPoolExecutor(max_workers=jobs)
    q = deque()
    try:
        q.extend(ex.submit(fn, it) for it in itertools.islice(src, ahead))
        while q:
            fut = q.popleft()
            for nxt in itertools.islice(src, 1):
                q.append(ex.submit(fn, nxt))
            yield fut.result()
    finally:
        # Leaving early -- a cancel, or an error -- must not then block on a
        # window's worth of queued decodes, which is what `with` would do.  Drop
        # everything that has not started; the few already running are short.
        for f in q:
            f.cancel()
        ex.shutdown(wait=False)


# --------------------------------------------------------------------------
# moving
# --------------------------------------------------------------------------
def destination(root, verdict_dir, rel, src):
    """<root>/<verdict>/<relative path>, disambiguated by content if needed."""
    dst = os.path.join(root, sanitize_component(verdict_dir, "unsorted"), rel)
    if not os.path.exists(lp(dst)):
        return dst
    stem, ext = os.path.splitext(dst)
    return f"{stem}_{hash6(src)}{ext}"


def move_file(src, dst, apply):
    if not apply:
        return dst
    os.makedirs(lp(os.path.dirname(dst)), exist_ok=True)
    shutil.move(lp(src), lp(dst))
    return dst


# --------------------------------------------------------------------------
# main walk
# --------------------------------------------------------------------------
def run(args):
    state = State(args.state)
    key = plan_key(vars(args))
    if args.clear_exclusions:
        state.clear_exclusions()
    if args.rescan:
        state.forget_plans()
    already = state.done() if not args.rescan else {}
    planned = state.plan(key) if not args.rescan else {}
    held_srcs = state.excluded()

    log(f"[scan] indexing {args.input}")
    out_roots = [os.path.normcase(os.path.realpath(d))
                 for d in (args.nonphoto_dir, args.review_dir) if d]
    # walk_tree prunes a single output root; the rest are filtered here.  Never
    # hand it args.input as the root to avoid -- that would prune the library
    # itself and quietly classify nothing.
    prune = out_roots[0] if out_roots else os.path.join(args.input, "\0")
    resolved = {}

    def in_output(parent):
        real = resolved.get(parent)
        if real is None:
            real = resolved[parent] = os.path.normcase(os.path.realpath(parent))
        return any(real == o or real.startswith(o + os.sep) for o in out_roots)

    files = []
    for parent, name, size, mtime in walk_tree(
            args.input, prune,
            lambda p, e: log(f"[scan] cannot read {p}: {e}")):
        if in_output(parent):
            continue
        if name.lower() in JUNK_NAMES:
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in PICTURE_EXTS and ext not in VIDEO_EXTS:
            continue
        src = os.path.join(parent, name)
        prev = already.get(src)
        if prev and prev[0] == size and abs(prev[1] - mtime) < 1e-6:
            continue
        files.append((src, ext, size, mtime))

    # A file the plan already answered for needs no model, only the move it was
    # always going to get.  Staleness is decided per file: same size, same
    # mtime, same plan key, or it goes back to the model.
    #
    # A held file is diverted before either branch.  Filtering the plan instead
    # would only push it into `todo` and pay the model to answer a question the
    # user has already overruled -- and that is what makes an exclusion survive
    # an edited threshold, which changes the plan key and empties `planned`.
    reuse, todo, held = [], [], []
    for item in files:
        src, _ext, size, mtime = item
        if src in held_srcs:
            held.append(item)
            continue
        p = planned.get(src)
        if p and p["size"] == size and abs(p["mtime"] - mtime) < 1e-6:
            reuse.append((item, Verdict(p["verdict"], p["label"] or "",
                                        p["p_photo"], p["p_label"], p["reason"])))
        else:
            todo.append(item)

    log(f"[scan] {len(files):,} files to classify"
        + (f" ({len(already):,} already decided)" if already else ""))
    if held:
        log(f"[plan] {len(held):,} held back by hand and left where they are")
    if reuse:
        log(f"[plan] {len(reuse):,} of them were already decided by the last "
            f"plan and are reused as-is"
            + (f"; {len(todo):,} still "
               f"{'needs' if len(todo) == 1 else 'need'} the model"
               if todo else ""))
    stale = state.stale_plans(key) if not args.rescan else 0
    if stale and not reuse:
        # Worth saying out loud: the user asked to continue and is about to wait
        # for a full pass anyway, and the reason is theirs to know.
        log(f"[plan] the {stale:,} decisions on file were made under different "
            f"settings and cannot be reused")
    # Carrying out half a plan and stopping.  Emptying `todo` here is all it
    # takes: the classifier below is only built when there is something to ask
    # it, and everything after the loop -- the report, the summary, the done
    # event -- already runs whether or not a model was ever loaded.
    if args.apply_only:
        if todo:
            log(f"[plan] --apply-only: {len(todo):,} undecided "
                f"{'file is' if len(todo) == 1 else 'files are'} left alone")
        todo = []
        if not reuse:
            log("[plan] nothing on file to apply")
    if not files or (args.apply_only and not reuse):
        state.close()
        return 0

    if args.dry_scan:
        log("[scan] --dry-scan: the model was not loaded, nothing classified")
        state.close()
        return 0
    # Loading torch costs seconds and hundreds of MB; a confirmed run whose plan
    # still stands has nothing to ask it.
    clf = Classifier(args.model, args.device, args.batch) if todo else None
    counts = {VERDICT_KEEP: 0, VERDICT_REVIEW: 0, VERDICT_MOVE: 0}
    rows = []
    t0 = time.time()

    if Image is not None:      # a run that only carries out a plan decodes nothing
        Image.MAX_IMAGE_PIXELS = args.max_pixels or None
    tap = StderrTap(enabled=pc.PROGRESS_JSON)

    # Decoding happens on a pool, one batch ahead of the GPU, so the two overlap
    # instead of taking turns.  The window is deliberately small: every slot in
    # it holds a decoded image.
    pending = []                      # [(item, images, verdict_or_None, noise)]
    queued = 0                        # images in `pending` still owed a forward pass

    def say_noise(noise, items):
        """Whatever the decoder muttered, said again with which file it read."""
        if not noise:
            return
        if len(items) == 1:
            src, ext, size, _mtime = items[0]
            for line in noise:
                log(f"[decode] {os.path.relpath(src, args.input)} "
                    f"(named {ext or 'no extension'}, really {sniff_format(src)}, "
                    f"{size:,} bytes): {line}")
        else:
            # Several files were in the decoder at once, so the line cannot be
            # pinned to one of them.  --jobs 1 buys back the exact attribution.
            names = ", ".join(os.path.relpath(i[0], args.input) for i in items)
            for line in noise:
                log(f"[decode] one of [{names}]: {line}")

    def settle(item, v):
        src, ext, size, mtime = item
        rel = os.path.relpath(src, args.input)
        if v.verdict == VERDICT_MOVE and args.nonphoto_dir:
            v.moved_to = move_file(src, destination(args.nonphoto_dir, v.label,
                                                    rel, src), args.apply)
        elif v.verdict == VERDICT_REVIEW and args.review_dir:
            v.moved_to = move_file(src, destination(args.review_dir, v.label,
                                                    rel, src), args.apply)
        counts[v.verdict] += 1
        rows.append((v.verdict, v.label, f"{v.p_photo:.4f}", f"{v.p_label:.4f}",
                     src, v.moved_to, v.reason, 0))
        # A dry run records too, as an unapplied plan.  That is what lets the
        # confirmed run that follows spend its time moving files instead of
        # asking the model the same question a second time.
        state.record(src, size, mtime, v, args.apply, key)

    def flush():
        """One forward pass for everything queued, then settle it in order."""
        nonlocal queued
        if not pending:
            return
        decoded = [p for p in pending if p[2] is None]
        if args.jobs > 1:
            say_noise(tap.drain(), [p[0] for p in decoded])
        images = [im for _item, imgs, v, _n in pending if v is None for im in imgs]
        scored = clf.probs(images) if images else []
        at = 0
        for item, imgs, v, noise in pending:
            if args.jobs <= 1:
                say_noise(noise, [item])
            if v is None:
                s = [clf.score(p) for p in scored[at:at + len(imgs)]]
                at += len(imgs)
                if item[1] in PICTURE_EXTS:
                    v = (heed_name(item[0], decide(*s[0], args)) if s else
                         Verdict(VERDICT_KEEP, "", 0.0, 0.0,
                                 "no image could be decoded"))
                else:
                    v = fold_video(s, args)
            settle(item, v)
        pending.clear()
        queued = 0
        # Commit on the batch boundary rather than every 200th row, so that the
        # window a SIGKILL can lose is one batch of decisions and not two
        # hundred -- and so that the moves this batch just made are durable
        # before the next one starts.
        state.commit()

    cancelled = False
    with tap, Stopper() as stop, Watchdog(args.input) as dog:
        # Carrying out decisions the plan already made needs no model at all --
        # only the move each one was always going to get.  It is still
        # cancellable, because it is the part that moves files.
        for n, (item, v) in enumerate(
                progress(reuse, total=len(reuse), desc="apply plan"), 1):
            settle(item, v)
            if n % args.batch == 0:
                state.commit()
            if stop.stopped:
                cancelled = True
                break
        state.commit()

        if todo and not cancelled:
            # Kept out of progress() so it can be closed deterministically: the
            # for-loop's `break` below leaves the generator suspended, and its
            # pool is only released when the generator is closed.
            stream = imap_bounded(lambda it: prepare(it, args, clf.crop, dog),
                                  todo, args.jobs, 2 * args.batch + args.jobs)
            try:
                for item, imgs, v in progress(stream, total=len(todo),
                                              desc="classify"):
                    # At --jobs 1 the decode above ran on this thread, so
                    # anything the tap caught belongs to this file and no other.
                    pending.append((item, imgs, v,
                                    tap.drain() if args.jobs <= 1 else None))
                    queued += len(imgs)
                    # The second bound stops a long run of EXIF-settled keeps
                    # from holding their moves and their state rows hostage to a
                    # full batch; the third settles what is in hand first.
                    if (stop.stopped or queued >= args.batch
                            or len(pending) >= 4 * args.batch):
                        flush()
                    if stop.stopped:
                        cancelled = True
                        break
                if not cancelled:
                    flush()
            finally:
                stream.close()
    state.commit()

    report = os.path.join(args.report_dir, "report_nonphoto.csv")
    os.makedirs(lp(args.report_dir), exist_ok=True)
    # Only an --apply run records anything, so only there can the database say
    # more than this run's own rows; a dry run reports exactly what it just did.
    def held_row(src):
        """A held file as the report sees it: whatever the model last said,
        with no destination, because nothing is going to happen to it."""
        p = planned.get(src)
        return ((p["verdict"] if p else VERDICT_KEEP), (p["label"] if p else "")
                or "", f"{p['p_photo'] if p else 0.0:.4f}",
                f"{p['p_label'] if p else 0.0:.4f}", src, "",
                "held back by hand", 1)

    out_rows = (state.rows() if args.apply
                else rows + [held_row(i[0]) for i in held])
    with open(lp(report), "w", newline="", encoding="utf-8-sig") as fh:
        c = csv.writer(fh)
        c.writerow(["verdict", "best_label", "p_photograph", "p_label",
                    "source", "destination", "reason", "excluded"])
        c.writerows(sorted(out_rows, key=lambda r: (r[0], -float(r[2]))))
    state.close()

    log("")
    # Held files were never up for classification, so they are not "left" in the
    # sense the caller cares about -- what is left is what the model has yet to
    # see, which is the number the apply/continue loop runs on.
    remaining = len(files) - len(rows) - len(held)
    # len(rows), not len(files): a cancelled run classified fewer than it found,
    # and reporting the number it set out to do would be a lie about the report.
    log(f"classified {len(rows):,} files in {time.time() - t0:.0f}s"
        + (f" (cancelled, {remaining:,} left)" if cancelled else ""))
    log(f"  kept in place        {counts[VERDICT_KEEP]:>10,}")
    log(f"  needs review         {counts[VERDICT_REVIEW]:>10,}"
        + (f"  -> {args.review_dir}" if args.review_dir else "  (no --review-dir)"))
    log(f"  moved as non-photo   {counts[VERDICT_MOVE]:>10,}"
        + (f"  -> {args.nonphoto_dir}" if args.nonphoto_dir else "  (no --nonphoto-dir)"))
    if held:
        log(f"  held back by hand    {len(held):>10,}  (left where they are)")
    log(f"  report               {report}")
    if args.apply_only and remaining:
        log("")
        log(f"{remaining:,} files are still undecided.  Run it again without "
            f"--apply-only to classify them.")
    if cancelled:
        log("")
        log("CANCELLED - every file above is in the report, and its decision "
            "is on file.  Re-run the same command to carry on where this "
            "stopped" + ("." if args.apply else
                         "; the decisions made so far will not be made twice."))
    elif not args.apply:
        log("")
        log("DRY RUN - nothing moved.  Read the report, then re-run with --apply.")
    if pc.PROGRESS_JSON:
        emit({"t": "done", "phase": "classify", "applied": bool(args.apply),
              "cancelled": cancelled, "seconds": round(time.time() - t0, 1),
              "report": report, "remaining": remaining,
              "kept": counts[VERDICT_KEEP], "review": counts[VERDICT_REVIEW],
              "moved": counts[VERDICT_MOVE], "total": len(rows),
              "excluded": len(held), "apply_only": bool(args.apply_only)})
    # 130 is what a shell reports for an interrupted command; the UI reads the
    # `cancelled` flag above and never gets as far as the exit code.
    return 130 if cancelled else 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="clean_library",
        description="Sort memes, screenshots and documents out of a photo "
                    "library, sending anything uncertain to a review folder.")
    p.add_argument("-i", "--input", required=True, help="library to sift")
    p.add_argument("--nonphoto-dir", help="destination for confident non-photos")
    p.add_argument("--review-dir", help="destination for uncertain files")
    p.add_argument("--apply", action="store_true",
                   help="actually move files (default is a dry run)")
    p.add_argument("--apply-only", action="store_true",
                   help="carry out the plan already on file and classify "
                        "nothing new; implies --apply")
    p.add_argument("--clear-exclusions", action="store_true",
                   help="release every file held back by hand, so the next "
                        "run decides them normally")
    p.add_argument("--keep-above", type=float, metavar="P",
                   default=PLAN_DEFAULTS["keep_above"],
                   help="photograph score at or above which a file is kept "
                        "untouched (default 0.60)")
    p.add_argument("--move-below", type=float, metavar="P",
                   default=PLAN_DEFAULTS["move_below"],
                   help="photograph score below which a file may be moved "
                        "(default 0.10; raise it to move more, at the cost of "
                        "more false calls)")
    p.add_argument("--label-above", type=float, metavar="P",
                   default=PLAN_DEFAULTS["label_above"],
                   help="the winning non-photo class must also score at least "
                        "this to move (default 0.20)")
    p.add_argument("--frames", type=int, default=PLAN_DEFAULTS["frames"],
                   help="frames sampled per video (default 3; all must agree)")
    p.add_argument("--batch", type=int, default=32,
                   help="images per forward pass (default 32; raise it on a "
                        "GPU with memory to spare, it is the main throughput "
                        "knob)")
    p.add_argument("--jobs", type=int, default=0, metavar="N",
                   help="threads decoding files ahead of the model "
                        "(default: one per core, capped at 8).  --jobs 1 "
                        "decodes serially, which is slower but attributes "
                        "decoder warnings to an exact file")
    p.add_argument("--model", default=PLAN_DEFAULTS["model"],
                   help="a CLIP or SigLIP model from Hugging Face (default "
                        "%(default)s; openai/clip-vit-base-patch32 is far "
                        "smaller and quicker, and less accurate)")
    p.add_argument("--device", help="cuda / mps / cpu (default: best available)")
    p.add_argument("--state", help="resume database "
                                   "(default: <report-dir>/.photo_classify.sqlite)")
    p.add_argument("--report-dir", help="where to write report_nonphoto.csv "
                                        "(default: the input directory)")
    p.add_argument("--rescan", action="store_true",
                   help="start fresh: throw away the plan from the last dry "
                        "run and classify everything again.  Without it, a dry "
                        "run's decisions are reused by the --apply run that "
                        "follows, which is what stops the model running twice")
    p.add_argument("--max-pixels", type=int, default=0,
                   help="Pillow decompression-bomb limit, 0 = unlimited")
    p.add_argument("--dry-scan", action="store_true",
                   help="only count what would be classified; do not load the model")
    p.add_argument("--progress-json", action="store_true",
                   help="emit machine-readable JSON-lines progress on stdout "
                        "instead of human-readable text (used by the UI)")
    p.add_argument("--version", action="version", version=VERSION)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    # log() and progress() are imported from photo_consolidate, so flipping the
    # flag there redirects this script's output too.
    pc.PROGRESS_JSON = args.progress_json
    # Before the check below: applying only what is on file is still applying,
    # and it needs a destination just as much.
    if args.apply_only:
        args.apply = True
    args.input = os.path.abspath(args.input)
    if not os.path.isdir(lp(args.input)):
        log(f"ERROR: input directory does not exist: {args.input}")
        return 2
    for attr in ("nonphoto_dir", "review_dir"):
        v = getattr(args, attr)
        if v:
            setattr(args, attr, os.path.abspath(v))
            if os.path.realpath(getattr(args, attr)) == os.path.realpath(args.input):
                log(f"ERROR: --{attr.replace('_', '-')} is the input directory.")
                return 2
    if args.apply and not (args.nonphoto_dir or args.review_dir):
        log("ERROR: --apply needs --nonphoto-dir and/or --review-dir.")
        return 2
    args.report_dir = report_dir_for(args.report_dir, args.nonphoto_dir,
                                     args.review_dir)
    args.state = args.state or state_path_for(args.report_dir)
    args.batch = max(1, args.batch)
    # Decoding is the part that scales with cores; past about eight threads a
    # spinning disk and the GIL take back whatever the ninth would have added.
    args.jobs = args.jobs if args.jobs > 0 else min(8, os.cpu_count() or 4)
    if not (0 <= args.move_below <= args.keep_above <= 1):
        log("ERROR: need 0 <= --move-below <= --keep-above <= 1")
        return 2
    try:
        return run(args)
    except KeyboardInterrupt:
        # Signalled a second time: the user asked to stop now and does not need
        # a traceback to tell them it worked.  Whatever the last batch committed
        # is still on disk and still resumable.
        log("")
        log("STOPPED - the last committed batch is in the resume database; "
            "the report was not rewritten.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
