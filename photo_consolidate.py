#!/usr/bin/env python3
"""
photo_consolidate.py - consolidate a messy photo/video backup into a
year/month tree, with global deduplication.

Phases:  scan -> plan -> apply -> near-dupes   (or `run` to chain the first three)

The source directory is opened read-only.  Nothing is ever written to it.
Dry-run is the default; `--apply` is required before a single byte is copied.

See README.md for the full design.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

VERSION = "1.1.0"

# Bumped whenever tier-2 hashing changes meaning.  A manifest carrying an older
# value has its cached `payload`/`pkey` columns cleared and recomputed, because
# comparing hashes produced by two different algorithms would silently miss
# duplicates (or, worse, invent them).  Byte hashing (`sha256`/`partial`) is
# not covered by this -- SHA-256 of a file is SHA-256 of a file.
DEDUP_ALGO = 2

# --------------------------------------------------------------------------
# optional third-party deps - each one degrades gracefully
# --------------------------------------------------------------------------
try:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HAVE_HEIF = True
except Exception:
    HAVE_HEIF = False

try:
    import exifread
    # exifread reports an unreadable file by calling logger.warning() with no
    # handler attached, so Python's last-resort handler prints it to stderr --
    # bare, and from inside a worker thread, so it names neither the file nor
    # the format.  That is the source of the "File format not recognized."
    # lines; the same failure is already reported per file, with the path and
    # what the file really is, by read_image_meta.  A .png with no EXIF is not
    # a problem at all, and it warns about that too.
    logging.getLogger("exifread").setLevel(logging.ERROR)
    HAVE_EXIFREAD = True
except Exception:
    HAVE_EXIFREAD = False

try:
    import imagehash
    HAVE_IMAGEHASH = True
except Exception:
    HAVE_IMAGEHASH = False

try:
    from tqdm import tqdm
    HAVE_TQDM = True
except Exception:
    HAVE_TQDM = False


# --------------------------------------------------------------------------
# output
#
# `log` and `progress` are the only places this program talks to the outside
# world, which is what makes a second front end cheap: --progress-json swaps
# both for machine-readable events without touching a single call site.
# --------------------------------------------------------------------------
PROGRESS_JSON = False
_PROGRESS_EVERY = 0.25          # seconds between progress events


_EMIT_LOCK = threading.Lock()


def emit(event: dict) -> None:
    """Write one JSON-lines event on stdout.

    Locked because byte-weighted progress is reported from the worker threads
    themselves, and two lines interleaved are two events lost.
    """
    line = json.dumps(event, default=str) + "\n"
    with _EMIT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def progress(iterable, total=None, desc=""):
    if PROGRESS_JSON:
        return _json_progress(iterable, total, desc)
    if HAVE_TQDM:
        return tqdm(iterable, total=total, desc=desc, unit="f",
                    smoothing=0.05, mininterval=0.5)
    return iterable


def _json_progress(iterable, total, desc):
    emit({"t": "progress", "desc": desc, "done": 0, "total": total})
    done = 0
    last = 0.0
    try:
        for item in iterable:
            yield item
            done += 1
            now = time.monotonic()
            if now - last >= _PROGRESS_EVERY:
                last = now
                emit({"t": "progress", "desc": desc, "done": done,
                      "total": total})
    finally:
        emit({"t": "progress", "desc": desc, "done": done, "total": total,
              "final": True})


def log(msg):
    if PROGRESS_JSON:
        emit({"t": "log", "msg": str(msg)})
    else:
        print(msg, flush=True)


# Enough of each container's opening bytes to name it when the extension lies.
_SIGNATURES = [
    (b"\xff\xd8\xff", "JPEG"), (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"GIF87a", "GIF"), (b"GIF89a", "GIF"), (b"BM", "BMP"),
    (b"II*\x00", "TIFF"), (b"MM\x00*", "TIFF"), (b"8BPS", "PSD"),
    (b"%PDF-", "PDF"), (b"PK\x03\x04", "ZIP-based"),
    (b"\x1aE\xdf\xa3", "Matroska/WebM"), (b"OggS", "Ogg"),
    (b"RIFF", "RIFF (AVI/WebP)"), (b"\x00\x00\x01\xba", "MPEG-PS"),
    (b"FLV\x01", "FLV"), (b"#!", "script"), (b"<", "text/markup"),
]


def sniff_format(path: str) -> str:
    """What a file actually is, from its first bytes.

    "File format not recognized" usually means the extension is lying -- a
    .mov that is really a text file, a .jpg that is a zero-byte stub -- so the
    name on disk is the least useful thing to report about it.  Only ever
    called for a file that already failed, so the extra read is bounded by how
    broken the library is.
    """
    try:
        with open(lp(path), "rb") as fh:
            head = fh.read(16)
    except OSError as e:
        return f"unreadable: {e.__class__.__name__}"
    if not head:
        return "empty file"
    # ISO-BMFF (MP4, MOV, HEIC, AVIF) names itself in a brand at offset 4.
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return f"ISO-BMFF brand {head[8:12].decode('ascii', 'replace').strip()}"
    for magic, name in _SIGNATURES:
        if head.startswith(magic):
            return name
    # A "photo" that is really text is usually a saved error page or an HTML
    # redirect that kept the original name -- worth saying so, because the hex
    # of "<!DOCTYPE" tells the reader nothing.
    if all(32 <= b < 127 or b in (9, 10, 13) for b in head):
        return "text, not an image"
    return "unknown, starts " + " ".join(f"{b:02x}" for b in head[:8])


class StderrTap:
    """Attribute what C libraries write to stderr to the file being read.

    OpenCV, libjpeg and libheif report a broken file by writing a line to file
    descriptor 2 from C.  Python never sees an exception, so the message
    reaches the log naming neither the file nor the format -- which is how a
    log fills up with bare "File format not recognized." lines that cannot be
    acted on.

    fd 2 is redirected once for a whole run rather than per file, so the check
    after each file is a single fstat and costs nothing on the overwhelming
    majority of files that write nothing.

    Off unless asked for: without --progress-json the bar comes from tqdm,
    which writes to stderr itself, and capturing it would replace a live
    progress bar with a heap of replayed log lines.
    """

    def __init__(self, enabled=True):
        self.enabled = enabled
        self._fh = None
        self._saved = None
        self._pos = 0

    def __enter__(self):
        if not self.enabled:
            return self
        try:
            sys.stderr.flush()
            self._fh = tempfile.TemporaryFile()
            self._saved = os.dup(2)
            os.dup2(self._fh.fileno(), 2)
        except (OSError, AttributeError, ValueError):
            self._release()     # no real fd 2 to hijack; carry on uncaptured
        return self

    def drain(self) -> list[str]:
        """The lines written to stderr since the last call."""
        if self._fh is None:
            return []
        try:
            end = os.fstat(self._fh.fileno()).st_size
            if end <= self._pos:
                return []
            self._fh.seek(self._pos)
            raw = self._fh.read(end - self._pos)
            self._pos = end
        except (OSError, ValueError):
            return []
        return [ln.strip() for ln in
                raw.decode("utf-8", "replace").splitlines() if ln.strip()]

    def _release(self):
        if self._saved is not None:
            try:
                os.dup2(self._saved, 2)
                os.close(self._saved)
            except OSError:
                pass
            self._saved = None
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __exit__(self, *exc):
        leftover = self.drain()
        self._release()
        for line in leftover:       # whatever arrived after the last file
            log(f"[stderr] {line}")
        return False


PMAP_CHUNK = 10000


# What one file costs beyond reading its bytes -- open, fsync, rename, a row in
# the manifest -- expressed in bytes, so that a thousand thumbnails and one
# movie can be added up on the same scale.  It only has to be the right order
# of magnitude: its job is to stop a run of tiny files from registering as no
# work at all.
FILE_OVERHEAD = 1 << 20


class _Meter:
    """Progress counted in work (bytes) as well as in files.

    A copy moves a 2 KB thumbnail and a 4 GB movie through the same file
    counter, so files-per-second says nothing about how long the rest will
    take.  Bytes do -- and they are reported as they move, not when a file
    completes, so a long file does not look like a stall.
    """
    def __init__(self, desc, total, work_total):
        self.desc, self.total, self.work_total = desc, total, work_total
        self.done = self.work = 0
        self.last = 0.0
        self.lock = threading.Lock()
        self._emit()

    def add(self, n):
        if n > 0:
            with self.lock:
                self.work += n
                self._emit()

    def step(self):
        with self.lock:
            self.done += 1
            self._emit()

    def close(self):
        with self.lock:
            self._emit(final=True)

    def _emit(self, final=False):
        now = time.monotonic()
        if not final and now - self.last < _PROGRESS_EVERY:
            return
        self.last = now
        ev = {"t": "progress", "desc": self.desc, "done": self.done,
              "total": self.total, "work": self.work,
              "work_total": self.work_total}
        if final:
            ev["final"] = True
        emit(ev)


def _no_tick(n):
    pass


def pmap(fn, items, workers, desc="", weight=None):
    """Threaded map that keeps only a bounded number of tasks in flight.

    `ThreadPoolExecutor.map` submits the whole iterable immediately, so a 500k
    file library builds 500k futures -- and holds every result -- before the
    first one is consumed.  Feeding it in chunks keeps memory flat.

    With `weight` (item -> bytes it will have to move), `fn` is called as
    `fn(item, tick)` and reports bytes through `tick(n)` as it goes; progress
    is then published in bytes as well as files.  Each item is topped up to its
    full weight when it finishes, so a failed or short file cannot leave the
    total unreachable.
    """
    if weight is None or not PROGRESS_JSON:
        call = fn if weight is None else (lambda item: fn(item, _no_tick))

        def gen():
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for i in range(0, len(items), PMAP_CHUNK):
                    yield from pool.map(call, items[i:i + PMAP_CHUNK])
        return progress(gen(), total=len(items), desc=desc)

    budgets = [max(0, int(weight(item) or 0)) for item in items]
    meter = _Meter(desc, len(items), sum(budgets) + FILE_OVERHEAD * len(items))

    def run(pair):
        item, budget = pair
        used = 0

        def tick(n):
            nonlocal used
            n = min(n, budget - used)   # a file that grew is not extra work
            if n > 0:
                used += n
                meter.add(n)
        try:
            return fn(item, tick)
        finally:
            meter.add(budget - used + FILE_OVERHEAD)

    def weighted():
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for i in range(0, len(items), PMAP_CHUNK):
                    chunk = list(zip(items[i:i + PMAP_CHUNK],
                                     budgets[i:i + PMAP_CHUNK]))
                    for res in pool.map(run, chunk):
                        yield res
                        meter.step()
        finally:
            meter.close()
    return weighted()


# --------------------------------------------------------------------------
# file classification
# --------------------------------------------------------------------------
PLAIN_PICTURE_EXTS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".bmp", ".dib",
    ".tif", ".tiff", ".webp", ".heic", ".heif", ".heics", ".hif",
    ".avif", ".avifs", ".mpo", ".insp", ".jxl", ".jp2", ".j2k", ".jpf", ".jpx",
}
RAW_EXTS = {
    ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".dng",
    ".orf", ".raf", ".rw2", ".pef", ".ptx", ".raw", ".rwl", ".srw", ".x3f",
    ".3fr", ".erf", ".mef", ".mos", ".iiq", ".k25", ".kdc", ".dcr",
}
PICTURE_EXTS = PLAIN_PICTURE_EXTS | RAW_EXTS
VIDEO_EXTS = {
    ".mp4", ".m4v", ".mov", ".qt", ".avi", ".mkv", ".wmv", ".mpg", ".mpeg",
    ".m2ts", ".mts", ".m2t", ".3gp", ".3g2", ".flv", ".f4v", ".webm", ".mod",
    ".tod", ".ogv", ".m2v", ".mpe", ".vob", ".asf", ".divx", ".dv", ".insv",
    ".mxf", ".rm", ".rmvb",
}
SIDECAR_EXTS = {".xmp", ".aae", ".thm", ".pp3", ".on1", ".dop"}
JUNK_NAMES = {
    "thumbs.db", "desktop.ini", ".ds_store", "picasa.ini", ".picasa.ini",
    "zbthumbnail.info", "ehthumbs.db", "album.dat", "albumtemp.dat",
}

MP4_LIKE = {".mp4", ".m4v", ".mov", ".qt", ".3gp", ".3g2"}

# Live Photo detection: a video no longer than this, sharing a stem with a
# still in the same source folder, is treated as that still's motion half.
LIVE_PHOTO_MAX_SECONDS = 4.0

# Any date candidate outside this window is treated as garbage, not as a date.
DATE_FLOOR = datetime(1990, 1, 1)

# Never generate an output path longer than this many characters.
MAX_DEST_PATH = 240

IS_WIN = os.name == "nt"


def classify(name: str) -> str:
    low = name.lower()
    if low in JUNK_NAMES:
        return "other"
    ext = os.path.splitext(low)[1]
    if ext in PICTURE_EXTS:
        return "picture"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in SIDECAR_EXTS:
        return "sidecar"
    return "other"


# --------------------------------------------------------------------------
# windows long-path handling
# --------------------------------------------------------------------------
def lp(path: str) -> str:
    """Return a path safe to hand to the OS, defeating Windows' MAX_PATH."""
    if not IS_WIN:
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC" + p[1:]
    return "\\\\?\\" + p


WIN_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WIN_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def sanitize_component(name: str, fallback: str = "unnamed") -> str:
    """Make a single path component safe on Windows."""
    s = WIN_ILLEGAL.sub("_", name).strip().rstrip(". ")
    if not s:
        return fallback
    if s.lower() in WIN_RESERVED or os.path.splitext(s)[0].lower() in WIN_RESERVED:
        s = "_" + s
    return s[:120]


# --------------------------------------------------------------------------
# hashing
# --------------------------------------------------------------------------
CHUNK = 1 << 20
EDGE = 64 * 1024


def is_device_src(src: str) -> bool:
    """A row imported straight into the library from a device has no file in
    Source; its `src` is a label, `device:<name>/<path>`, never a path."""
    return src.startswith("device:")


def bytes_path(src: str, dest, output_root: str) -> str:
    """Where a row's bytes can be read.  A device row's only copy is the one
    in the library; every other row is read from its source, as always."""
    if is_device_src(src) and dest:
        return os.path.join(output_root, dest.replace("/", os.sep))
    return src


def sha256_file(path: str, tick=None) -> str:
    h = hashlib.sha256()
    with open(lp(path), "rb") as fh:
        while True:
            b = fh.read(CHUNK)
            if not b:
                break
            h.update(b)
            if tick:
                tick(len(b))
    return h.hexdigest()


def partial_hash_file(path: str, size: int) -> str:
    """Cheap fingerprint: first and last 64KB plus the size."""
    h = hashlib.sha256()
    h.update(str(size).encode())
    with open(lp(path), "rb") as fh:
        h.update(fh.read(EDGE))
        if size > 2 * EDGE:
            fh.seek(-EDGE, os.SEEK_END)
            h.update(fh.read(EDGE))
    return h.hexdigest()


def hash6(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "surrogateescape")).hexdigest()[:6]


# --------------------------------------------------------------------------
# tier-2 "payload" hashing
#
# A metadata strip / re-save rewrites a file's headers but leaves the
# compressed image payload byte-for-byte identical.  Hashing just the payload
# therefore catches exactly that case without paying for a full decode of
# every picture in the library.  Falls back to a decoded-pixel hash only when
# --deep-pixel is given.
# --------------------------------------------------------------------------
# A scan shorter than this is not enough content to identify an image by.  Two
# JPEGs truncated to an empty scan would otherwise collide on their SOS headers
# alone -- the same way truncated PNGs used to collide on IHDR.
MIN_JPEG_ENTROPY = 256


def _entropy_end(data: bytes, j: int, n: int) -> int:
    """Offset of the marker that terminates the entropy-coded data at `j`.

    Inside a scan, a literal 0xFF is byte-stuffed as FF 00, and FF D0-D7 are
    restart markers; neither ends the scan.  Anything else does.
    """
    while True:
        k = data.find(b"\xff", j)
        if k < 0 or k + 1 >= n:
            return n
        b = data[k + 1]
        if b == 0x00 or 0xD0 <= b <= 0xD7:
            j = k + 2
            continue
        return k


def jpeg_payload_hash(data: bytes):
    """Hash every non-APPn/COM segment plus the entropy-coded scans, up to EOI.

    Stopping at EOI rather than at end-of-file is what makes this survive the
    trailing bytes that gallery apps, messengers and backup tools routinely
    append -- without it, a padded copy of a photo hashes differently from the
    original and tier-2 never matches the two.
    """
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    h = hashlib.sha256()
    i = 2
    n = len(data)
    entropy = 0
    saw_scan = False
    while i + 1 < n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:                      # fill byte
            i += 1
            continue
        if marker == 0xD8 or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            i += 2
            continue
        if marker == 0xD9:                      # EOI: trailing junk is not payload
            break
        if i + 4 > n:
            return None
        seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
        if seglen < 2 or i + 2 + seglen > n:
            return None
        if marker == 0xDA:                      # start of scan
            h.update(b"\xda")
            h.update(data[i + 4:i + 2 + seglen])        # scan header
            j = i + 2 + seglen
            end = _entropy_end(data, j, n)
            h.update(data[j:end])                       # entropy-coded data
            entropy += end - j
            saw_scan = True
            i = end
            continue
        if not (0xE0 <= marker <= 0xEF or marker == 0xFE):   # skip APPn / COM
            h.update(bytes([marker]))
            h.update(data[i + 4:i + 2 + seglen])
        i += 2 + seglen
    if not saw_scan or entropy < MIN_JPEG_ENTROPY:
        return None
    return h.hexdigest()


def png_payload_hash(data: bytes):
    """Hash IHDR/PLTE/IDAT, or None if the file is not a fully intact PNG.

    Returning a hash for a *partially* parsed PNG is how you lose data: a file
    truncated inside its first IDAT hashes its IHDR alone, so any two truncated
    PNGs that happen to share dimensions and colour type look byte-identical to
    tier-2 and one of them gets dropped.  A backup drive is full of exactly such
    half-written files, so the chunk walk has to reach IEND before its result
    means anything.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    h = hashlib.sha256()
    i = 8
    n = len(data)
    saw_idat = False
    saw_iend = False
    while i + 8 <= n:
        length = struct.unpack(">I", data[i:i + 4])[0]
        ctype = data[i + 4:i + 8]
        if length > n or i + 12 + length > n:    # truncated chunk
            return None
        if ctype in (b"IHDR", b"PLTE", b"IDAT"):
            h.update(ctype)
            h.update(data[i + 8:i + 8 + length])
            if ctype == b"IDAT":
                saw_idat = True
        if ctype == b"IEND":
            saw_iend = True
            break
        i += 12 + length
    if not (saw_idat and saw_iend):
        return None
    return h.hexdigest()


def payload_hash_file(path: str, ext: str, deep: bool = False):
    """Return a hash of image content that is invariant to metadata edits."""
    try:
        if ext in (".jpg", ".jpeg", ".jpe", ".jfif"):
            with open(lp(path), "rb") as fh:
                return jpeg_payload_hash(fh.read())
        if ext == ".png":
            with open(lp(path), "rb") as fh:
                return png_payload_hash(fh.read())
        if deep and HAVE_PIL and ext not in RAW_EXTS:
            with Image.open(lp(path)) as im:
                # Hash every frame, not just the first.  `convert("RGB")` on an
                # animation silently yields frame 0, which would make any two
                # GIFs (or multi-page TIFFs) sharing an opening frame look like
                # the same image and collapse one of them.
                frames = getattr(im, "n_frames", 1)
                h = hashlib.sha256()
                h.update(f"{frames}:{im.size[0]}x{im.size[1]}:".encode())
                for idx in range(frames):
                    if frames > 1:
                        im.seek(idx)
                    h.update(im.convert("RGB").tobytes())
                return h.hexdigest()
    except Exception:
        return None
    return None


# --------------------------------------------------------------------------
# date extraction
# --------------------------------------------------------------------------
_EXIF_ORIGINAL = 36867      # DateTimeOriginal
_EXIF_DIGITIZED = 36868     # DateTimeDigitized
_EXIF_DATETIME = 306        # DateTime (file change)

_DT_PATTERNS = (
    "%Y:%m:%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y:%m:%d %H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%d",
)


def parse_dt(value) -> datetime | None:
    if value is None:
        return None
    s = str(value).strip().strip("\x00").rstrip("Z ")
    if not s or s.startswith(("0000", "    ")):
        return None
    s = s.replace("/", ":")
    for pat in _DT_PATTERNS:
        try:
            dt = datetime.strptime(s, pat)
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            continue
    # trailing subseconds / timezone we do not care about
    m = re.match(r"(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})", s)
    if m:
        try:
            return datetime(*(int(x) for x in m.groups()))
        except ValueError:
            return None
    return None


def sane(dt: datetime | None, ceiling: datetime) -> datetime | None:
    if dt is None:
        return None
    return dt if DATE_FLOOR <= dt <= ceiling else None


# ---- native HEIC/HEIF/AVIF EXIF (no pillow-heif needed) --------------------
# Apple stores EXIF in an ISO-BMFF `meta` box rather than in a TIFF/JPEG
# header, so Pillow and exifread both come up empty on a .heic.  Without this
# every iPhone photo would fall through to the filename/mtime tiers.
HEIF_EXTS = {".heic", ".heif", ".heics", ".hif", ".avif", ".avifs"}

# A format we can read dates out of but do not recognise as a picture would be
# filed as "other" and left behind -- .hif and .avifs were in exactly that state.
assert HEIF_EXTS <= PICTURE_EXTS, \
    f"HEIF extensions missing from PICTURE_EXTS: {sorted(HEIF_EXTS - PICTURE_EXTS)}"

_TIFF_DATETIME = 0x0132
_TIFF_EXIF_IFD = 0x8769
_TIFF_DTO = 0x9003
_TIFF_DTD = 0x9004
_TIFF_PIXEL_X = 0xA002
_TIFF_PIXEL_Y = 0xA003
_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8,
              11: 4, 12: 8, 13: 4}


def _fullbox(fh):
    """Read a FullBox version/flags header -> (version, flags)."""
    raw = fh.read(4)
    if len(raw) < 4:
        return None, None
    return raw[0], int.from_bytes(raw[1:], "big")


def _heif_item_types(fh, body, stop):
    """Parse an `iinf` box -> {item_id: item_type_bytes}."""
    fh.seek(body)
    ver, _ = _fullbox(fh)
    if ver is None:
        return {}
    n = int.from_bytes(fh.read(2 if ver == 0 else 4), "big")
    out = {}
    for _ in range(n):
        pos = fh.tell()
        if pos + 8 > stop:
            break
        head = fh.read(8)
        if len(head) < 8:
            break
        size = int.from_bytes(head[:4], "big")
        if head[4:8] != b"infe" or size < 12 or pos + size > stop:
            break
        iver, _ = _fullbox(fh)
        if iver is None:
            break
        if iver >= 2:
            idlen = 2 if iver == 2 else 4
            item_id = int.from_bytes(fh.read(idlen), "big")
            fh.read(2)                      # protection_index
            out[item_id] = fh.read(4)       # item_type
        fh.seek(pos + size)
    return out


def _heif_item_extent(fh, body, stop, wanted_ids):
    """Parse an `iloc` box -> (absolute_offset, length) for the first wanted id."""
    fh.seek(body)
    ver, _ = _fullbox(fh)
    if ver is None:
        return None
    b = fh.read(2)
    if len(b) < 2:
        return None
    offset_size, length_size = b[0] >> 4, b[0] & 0xF
    base_size = b[1] >> 4
    index_size = (b[1] & 0xF) if ver in (1, 2) else 0
    n = int.from_bytes(fh.read(2 if ver < 2 else 4), "big")

    def num(width):
        return int.from_bytes(fh.read(width), "big") if width else 0

    for _ in range(n):
        if fh.tell() >= stop:
            break
        item_id = num(2 if ver < 2 else 4)
        if ver in (1, 2):
            fh.read(2)                      # construction_method
        fh.read(2)                          # data_reference_index
        base = num(base_size)
        extents = int.from_bytes(fh.read(2), "big")
        first = None
        for _e in range(extents):
            if index_size:
                num(index_size)
            off, ln = num(offset_size), num(length_size)
            if first is None:
                first = (base + off, ln)
        if item_id in wanted_ids and first and first[1]:
            return first
    return None


def read_heif_exif_blob(path: str) -> bytes | None:
    """Pull the raw TIFF/EXIF payload out of a HEIC/HEIF/AVIF file."""
    try:
        size = os.path.getsize(lp(path))
        with open(lp(path), "rb") as fh:
            for typ, body, stop in _iter_atoms(fh, size):
                if typ != b"meta":
                    continue
                fh.seek(body)
                if _fullbox(fh)[0] is None:      # meta is a FullBox
                    return None
                items, extent = {}, None
                sub = list(_iter_atoms(fh, stop))
                for t2, b2, s2 in sub:
                    if t2 == b"iinf":
                        items = _heif_item_types(fh, b2, s2)
                if not items:
                    return None
                wanted = {i for i, t in items.items() if t == b"Exif"}
                if not wanted:
                    return None
                for t2, b2, s2 in sub:
                    if t2 == b"iloc":
                        extent = _heif_item_extent(fh, b2, s2, wanted)
                if not extent:
                    return None
                off, ln = extent
                if off + ln > size or ln > (8 << 20):
                    ln = min(ln, max(0, size - off), 8 << 20)
                if ln <= 4:
                    return None
                fh.seek(off)
                blob = fh.read(ln)
                # ExifDataBlock: uint32 offset to the TIFF header, then payload.
                skip = int.from_bytes(blob[:4], "big") + 4
                if 0 <= skip < len(blob) - 8 and blob[skip:skip + 2] in (b"II", b"MM"):
                    return blob[skip:]
                for magic in (b"II*\x00", b"MM\x00*"):
                    i = blob.find(magic, 0, 64)
                    if i >= 0:
                        return blob[i:]
                return None
    except Exception:
        return None
    return None


def parse_tiff_exif(blob: bytes):
    """Minimal TIFF IFD walk -> (dt_original, dt_create, width, height, count)."""
    dto = dtd = dtm = None
    w = h = None
    count = 0
    try:
        if len(blob) < 8 or blob[:2] not in (b"II", b"MM"):
            return dto, dtd, w, h, count
        end = "little" if blob[:2] == b"II" else "big"

        def u16(o):
            return int.from_bytes(blob[o:o + 2], end)

        def u32(o):
            return int.from_bytes(blob[o:o + 4], end)

        def read_ifd(off, depth=0):
            nonlocal dto, dtd, dtm, w, h, count
            if depth > 2 or off <= 0 or off + 2 > len(blob):
                return
            n = u16(off)
            if n > 512:
                return
            count += n
            for i in range(n):
                e = off + 2 + i * 12
                if e + 12 > len(blob):
                    return
                tag, typ, cnt = u16(e), u16(e + 2), u32(e + 4)
                width = _TYPE_SIZE.get(typ)
                if not width:
                    continue
                total = width * cnt
                val = e + 8 if total <= 4 else u32(e + 8)
                if tag in (_TIFF_DTO, _TIFF_DTD, _TIFF_DATETIME):
                    if 0 < total <= 64 and val + total <= len(blob):
                        text = blob[val:val + total].split(b"\x00")[0]
                        got = parse_dt(text.decode("ascii", "ignore"))
                        if tag == _TIFF_DTO:
                            dto = dto or got
                        elif tag == _TIFF_DTD:
                            dtd = dtd or got
                        else:
                            dtm = dtm or got
                elif tag in (_TIFF_PIXEL_X, _TIFF_PIXEL_Y) and cnt == 1:
                    v = u16(val) if typ == 3 else u32(val)
                    if tag == _TIFF_PIXEL_X:
                        w = w or v or None
                    else:
                        h = h or v or None
                elif tag == _TIFF_EXIF_IFD and cnt == 1:
                    read_ifd(u32(e + 8), depth + 1)

        read_ifd(u32(4))
    except Exception:
        pass
    # match the JPEG path: DateTimeDigitized outranks IFD0 DateTime
    return dto, (dtd or dtm), w, h, count


def read_image_meta(path: str, ext: str):
    """-> (dt_original, dt_create, width, height, exif_tag_count, problem)

    `problem` names a decode failure so the caller can record it against this
    file.  It used to be swallowed, which left the only trace of a broken file
    in whatever libjpeg or libheif chose to print on stderr -- a bare line, on
    a worker thread, naming neither the file nor the format.
    """
    dto = dtc = None
    w = h = None
    count = 0
    problem = None
    if HAVE_PIL and ext not in RAW_EXTS:
        try:
            with Image.open(lp(path)) as im:
                w, h = im.size
                try:
                    ex = im.getexif()
                except Exception:
                    ex = None
                if ex:
                    count = len(ex)
                    dto = parse_dt(ex.get(_EXIF_ORIGINAL))
                    dtc = parse_dt(ex.get(_EXIF_DIGITIZED)) or parse_dt(ex.get(_EXIF_DATETIME))
                    if dto is None or dtc is None:
                        try:
                            sub = ex.get_ifd(0x8769)
                        except Exception:
                            sub = None
                        if sub:
                            count += len(sub)
                            dto = dto or parse_dt(sub.get(_EXIF_ORIGINAL))
                            dtc = dtc or parse_dt(sub.get(_EXIF_DIGITIZED))
        except Exception as e:
            # Not fatal: the fallbacks below still recover a date from many
            # files Pillow cannot open at all.  Only worth reporting if they
            # all miss, so it is held rather than logged here.
            problem = f"{type(e).__name__}: {e}"
    if (dto is None and dtc is None) and ext in HEIF_EXTS:
        blob = read_heif_exif_blob(path)
        if blob:
            hdto, hdtc, hw, hh, hcount = parse_tiff_exif(blob)
            dto, dtc = dto or hdto, dtc or hdtc
            w, h = w or hw, h or hh
            count = max(count, hcount)
    if (dto is None and dtc is None) and HAVE_EXIFREAD:
        try:
            with open(lp(path), "rb") as fh:
                tags = exifread.process_file(fh, details=False,
                                             stop_tag="EXIF DateTimeDigitized")
            if tags:
                count = max(count, len(tags))
                dto = dto or parse_dt(tags.get("EXIF DateTimeOriginal"))
                dtc = dtc or parse_dt(tags.get("EXIF DateTimeDigitized")) \
                    or parse_dt(tags.get("Image DateTime"))
                if w is None:
                    try:
                        w = int(str(tags.get("EXIF ExifImageWidth") or 0)) or None
                        h = int(str(tags.get("EXIF ExifImageLength") or 0)) or None
                    except Exception:
                        pass
        except Exception as e:
            if problem is None:
                problem = f"{type(e).__name__}: {e}"
    if problem is not None and (dto or dtc or w):
        problem = None              # a fallback rescued it; nothing to report
    return dto, dtc, w, h, count, problem


# ---- mp4 / mov atom walking -----------------------------------------------
_MP4_EPOCH = datetime(1904, 1, 1)
_QT_DATE_RE = re.compile(rb"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})")


def _iter_atoms(fh, end):
    while True:
        pos = fh.tell()
        if pos + 8 > end:
            return
        head = fh.read(8)
        if len(head) < 8:
            return
        size = struct.unpack(">I", head[:4])[0]
        typ = head[4:8]
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                return
            size = struct.unpack(">Q", ext)[0]
            body = pos + 16
        elif size == 0:
            size = end - pos
            body = pos + 8
        else:
            body = pos + 8
        if size < 8 or pos + size > end:
            return
        yield typ, body, pos + size
        fh.seek(pos + size)


def read_video_meta(path: str, ext: str):
    """-> (creation_datetime|None, duration_seconds|None)"""
    if ext not in MP4_LIKE:
        return None, None
    created = None
    duration = None
    qt_date = None
    try:
        size = os.path.getsize(lp(path))
        with open(lp(path), "rb") as fh:
            for typ, body, stop in _iter_atoms(fh, size):
                if typ != b"moov":
                    continue
                fh.seek(body)
                for t2, b2, s2 in _iter_atoms(fh, stop):
                    if t2 == b"mvhd":
                        fh.seek(b2)
                        ver = fh.read(4)[0]
                        if ver == 1:
                            raw = fh.read(28)
                            ct, _mt, ts, dur = struct.unpack(">QQIQ", raw)
                        else:
                            raw = fh.read(16)
                            ct, _mt, ts, dur = struct.unpack(">IIII", raw)
                        if ct:
                            try:
                                created = _MP4_EPOCH + timedelta(seconds=ct)
                            except OverflowError:
                                created = None
                        if ts:
                            duration = dur / ts
                    elif t2 in (b"udta", b"meta") and qt_date is None:
                        fh.seek(b2)
                        blob = fh.read(min(s2 - b2, 1 << 16))
                        m = _QT_DATE_RE.search(blob)
                        if m:
                            try:
                                qt_date = datetime(*(int(x) for x in m.groups()))
                            except ValueError:
                                qt_date = None
                    fh.seek(s2)
                break
    except Exception:
        return created or qt_date, duration
    # Apple writes wall-clock local time in udta; mvhd is nominally UTC and is
    # frequently wrong.  Prefer the string when we have one.
    return (qt_date or created), duration



# ---- video tracks ----------------------------------------------------------
# How long any one video may spend inside the decoder before it is abandoned.
# Sampling three frames of a healthy clip is well under a second even on a
# spinning disk, so this is a stall detector, not a budget.
VIDEO_DECODE_TIMEOUT = 30.0


def has_video_track(path: str, ext: str):
    """Does this MP4-like container actually carry a video track?

    -> True / False, or None when we cannot tell (a container we do not parse,
    or a header that would not read), which callers must treat as "try it".

    Worth asking before handing a file to a decoder: an audio-only .mp4 is a
    perfectly valid file that no amount of seeking will ever yield a frame
    from, and some decoder builds hunt for one indefinitely rather than saying
    so.  The answer is four nested boxes away -- moov/trak/mdia/hdlr -- and
    costs a couple of short reads against the header.
    """
    if ext not in MP4_LIKE:
        return None
    try:
        size = os.path.getsize(lp(path))
        with open(lp(path), "rb") as fh:
            for typ, body, stop in _iter_atoms(fh, size):
                if typ != b"moov":
                    continue
                fh.seek(body)
                saw_handler = False
                for t2, b2, s2 in _iter_atoms(fh, stop):
                    if t2 == b"trak":
                        fh.seek(b2)
                        for t3, b3, s3 in _iter_atoms(fh, s2):
                            if t3 == b"mdia":
                                fh.seek(b3)
                                for t4, b4, s4 in _iter_atoms(fh, s3):
                                    if t4 == b"hdlr":
                                        # fullbox(4) + pre_defined(4), then the
                                        # four-character handler type.
                                        fh.seek(b4 + 8)
                                        if fh.read(4) == b"vide":
                                            return True
                                        saw_handler = True
                                    fh.seek(s4)
                            fh.seek(s3)
                    fh.seek(s2)
                # Every track named its handler and none of them was video.
                return False if saw_handler else None
    except Exception:
        return None
    return None


def call_with_timeout(fn, timeout: float, default=None):
    """Run `fn()` on a throwaway thread; give up on it after `timeout`.

    -> (finished, value).  `finished` is False when the deadline passed.

    A decoder wedged inside a C call holds no GIL and answers no signal, so
    there is no way to interrupt it -- the thread is abandoned, not joined.
    That leaks one thread (and its file handle) per stuck file, which is the
    price of the run finishing at all instead of stopping on the first one.
    """
    box = []

    def target():
        try:
            box.append(fn())
        except BaseException:
            pass

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, default
    return True, (box[0] if box else default)


# ---- filename dates --------------------------------------------------------
_FN_PATTERNS = (
    re.compile(r"(?<!\d)(19|20)(\d{2})[-_.:]?(0[1-9]|1[0-2])[-_.:]?(0[1-9]|[12]\d|3[01])"
               r"(?:[-_ T]?([01]\d|2[0-3])[-_.:]?([0-5]\d)(?:[-_.:]?([0-5]\d))?)?(?!\d)"),
)


def date_from_name(name: str) -> datetime | None:
    for pat in _FN_PATTERNS:
        for m in pat.finditer(name):
            c, yy, mm, dd, hh, mi, ss = m.groups()
            try:
                return datetime(int(c + yy), int(mm), int(dd),
                                int(hh or 0), int(mi or 0), int(ss or 0))
            except ValueError:
                continue
    return None


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------
SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS files(
    id            INTEGER PRIMARY KEY,
    src           TEXT UNIQUE NOT NULL,
    parent        TEXT NOT NULL,
    name          TEXT NOT NULL,
    ext           TEXT NOT NULL,
    size          INTEGER NOT NULL,
    mtime         REAL NOT NULL,
    kind          TEXT NOT NULL,
    meta_done     INTEGER NOT NULL DEFAULT 0,
    ts            TEXT,
    ts_source     TEXT,
    ts_note       TEXT,
    width         INTEGER,
    height        INTEGER,
    exif_count    INTEGER NOT NULL DEFAULT 0,
    duration      REAL,
    partial       TEXT,
    sha256        TEXT,
    payload       TEXT,
    pkey          TEXT,
    dhash         TEXT,
    phash         TEXT,
    action        TEXT,
    dup_of        INTEGER,
    dup_tier      INTEGER,
    dest          TEXT,
    pair_of       INTEGER,
    seen_run      TEXT,
    copied        INTEGER NOT NULL DEFAULT 0,
    verified      INTEGER NOT NULL DEFAULT 0,
    excluded      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_files_size    ON files(size);
CREATE INDEX IF NOT EXISTS ix_files_sha     ON files(sha256);
CREATE INDEX IF NOT EXISTS ix_files_payload ON files(payload);
CREATE INDEX IF NOT EXISTS ix_files_pkey    ON files(pkey);
CREATE INDEX IF NOT EXISTS ix_files_action  ON files(action);
CREATE INDEX IF NOT EXISTS ix_files_parent  ON files(parent);
CREATE INDEX IF NOT EXISTS ix_files_kind    ON files(kind);
CREATE INDEX IF NOT EXISTS ix_files_dup_of  ON files(dup_of);
CREATE INDEX IF NOT EXISTS ix_files_dest    ON files(dest);
-- The UI's gallery paging.  Every gallery query is "filter by action, order by
-- date", paged with a row-value cursor (ts,id) > (?,?); these let SQLite seek
-- straight to the cursor instead of sorting.  Measured on a 500k-row manifest,
-- a deep page goes from ~435ms to ~0.1ms, and stays flat however deep it goes.
-- The columns must be plain: an expression like IFNULL(ts,'') in the ORDER BY
-- cannot be used as a seek key, which is what made an earlier attempt slow.
CREATE INDEX IF NOT EXISTS ix_files_grid    ON files(action, ts, id);
-- `copied` sits between action and ts, so this cannot replace ix_files_grid --
-- it only serves views that pin copied (Library, Pending), where without it a
-- first page costs ~470ms.
CREATE INDEX IF NOT EXISTS ix_files_pend    ON files(action, copied, ts, id);
-- Date ordering with no action filter, for the Source view.
CREATE INDEX IF NOT EXISTS ix_files_date    ON files(ts, id);

CREATE TABLE IF NOT EXISTS errors(
    id INTEGER PRIMARY KEY, file_id INTEGER, phase TEXT, path TEXT, message TEXT
);

CREATE TABLE IF NOT EXISTS folders(
    src_dir TEXT PRIMARY KEY, folder_name TEXT NOT NULL
);

-- `cluster` and `cluster_size` are written by the clustering half of the
-- near-dupes phase, so the gallery can page a Near duplicates view straight
-- from here instead of re-reading report_near_duplicates.csv.  NULL means
-- "fingerprinted but in no cluster", which is the common case.
-- `excluded` is the gallery's: a picture in a cluster the user has looked at
-- and decided not to keep.  Nothing here acts on it -- this phase reports and
-- never deletes -- it is the record of a decision, kept beside the cluster it
-- was made about so re-running the pass does not lose it.
CREATE TABLE IF NOT EXISTS nd(
    path TEXT PRIMARY KEY, dhash TEXT, phash TEXT, w INTEGER, h INTEGER,
    cluster INTEGER, cluster_size INTEGER,
    excluded INTEGER NOT NULL DEFAULT 0
);
-- What each import has already checked, per device, so the next import only
-- transfers files that were added since.  `outcome` is 'new' (placed) or
-- 'known' (the library already had it).  A device file matches its row only
-- while its size and mtime are unchanged.
CREATE TABLE IF NOT EXISTS imported(
    device TEXT NOT NULL, persistent_id TEXT NOT NULL, rel_path TEXT NOT NULL,
    size INTEGER NOT NULL, mtime REAL NOT NULL, sha256 TEXT,
    outcome TEXT NOT NULL, file_id INTEGER, at TEXT NOT NULL,
    PRIMARY KEY(device, persistent_id)
);
-- ix_nd_cluster is created by _migrate rather than here: on a manifest older
-- than these columns the CREATE TABLE above is a no-op, so an index over
-- `cluster` in this script would fail before the ALTER TABLEs could add it.
"""


MANIFEST_NAME = ".photo_consolidate.sqlite"


class Manifest:
    def __init__(self, out_root: str):
        os.makedirs(lp(out_root), exist_ok=True)
        self.path = os.path.join(out_root, MANIFEST_NAME)
        self.db = sqlite3.connect(lp(self.path), timeout=60)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()
        self._gate_dedup_algo()
        self.db.commit()

    def _migrate(self):
        """Add columns introduced after a manifest was first created."""
        have = {r[1] for r in self.db.execute("PRAGMA table_info(files)")}
        for col, decl in (("seen_run", "TEXT"),
                          ("excluded", "INTEGER NOT NULL DEFAULT 0"),
                          ("dhash", "TEXT"), ("phash", "TEXT"),
                          ("imported_run", "TEXT")):
            if col not in have:
                self.db.execute(f"ALTER TABLE files ADD COLUMN {col} {decl}")
        # A manifest written before the gallery had a Near duplicates view has
        # the fingerprints but not the cluster they fell into.  The columns are
        # added empty; the next near-dupes run fills them.
        have = {r[1] for r in self.db.execute("PRAGMA table_info(nd)")}
        for col, decl in (("cluster", "INTEGER"), ("cluster_size", "INTEGER"),
                          ("excluded", "INTEGER NOT NULL DEFAULT 0")):
            if col not in have:
                self.db.execute(f"ALTER TABLE nd ADD COLUMN {col} {decl}")
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_nd_cluster "
                        "ON nd(cluster, path)")
        # The gallery's Imported view: one import's rows, by date.  Created here
        # rather than in SCHEMA for the same reason as ix_nd_cluster.
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_files_imported "
                        "ON files(imported_run, ts, id)")

    def _gate_dedup_algo(self):
        """Drop tier-2 caches written by an older, differently-behaved hash.

        Comparing a hash produced by one algorithm against one produced by
        another is not a comparison at all -- it silently misses duplicates, and
        an older version of this tool wrote payload hashes that could collide
        across unrelated images.  Byte hashes are untouched: SHA-256 does not
        change its mind.
        """
        stored = self.get("dedup_algo")
        if stored == str(DEDUP_ALGO):
            return
        n = self.db.execute(
            "SELECT COUNT(*) FROM files WHERE payload IS NOT NULL "
            "OR pkey IS NOT NULL").fetchone()[0]
        if n:
            log(f"[manifest] tier-2 algorithm changed "
                f"({stored or 'pre-versioning'} -> {DEDUP_ALGO}): "
                f"recomputing {n:,} cached image hashes")
        self.db.execute("UPDATE files SET payload=NULL, pkey=NULL")
        self.set("dedup_algo", DEDUP_ALGO)

    def recheck(self):
        """Force every cached hash to be recomputed on the next plan."""
        self.db.execute("UPDATE files SET payload=NULL, pkey=NULL, "
                        "partial=NULL, sha256=NULL, dhash=NULL, phash=NULL, "
                        "meta_done=0")
        self.commit()

    def set(self, key, value):
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, str(value)))

    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def error(self, file_id, phase, path, message):
        self.db.execute(
            "INSERT INTO errors(file_id,phase,path,message) VALUES(?,?,?,?)",
            (file_id, phase, path, str(message)[:500]))

    def commit(self):
        self.db.commit()

    def close(self):
        try:
            self.db.commit()
        finally:
            self.db.close()


# --------------------------------------------------------------------------
# phase: scan
# --------------------------------------------------------------------------
def walk_tree(root: str, out_root_real: str, on_error, on_dir=None,
              on_skip=None):
    """Depth-first walk that never follows symlinks/junctions and never
    descends into the output directory.

    `on_dir` is called for each directory successfully listed -- the stale-row
    sweep needs to know which folders were actually read, so that a directory
    that errored this run is not mistaken for one whose files were deleted.
    """
    stack = [root]
    seen_dirs = set()
    out_norm = os.path.normcase(out_root_real)
    while stack:
        d = stack.pop()
        try:
            real = os.path.realpath(d)
        except Exception:
            real = d
        # normcase here too: without it a case-insensitive filesystem walks the
        # same directory twice under two spellings, producing two rows for one
        # file and a spurious collision rename.
        real = os.path.normcase(real)
        if real in seen_dirs:
            continue
        seen_dirs.add(real)
        if real == out_norm or real.startswith(out_norm + os.sep):
            continue
        try:
            with os.scandir(lp(d)) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            if on_skip:
                                on_skip(os.path.join(d, entry.name), "symlink")
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(os.path.join(d, entry.name))
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            yield d, entry.name, st.st_size, st.st_mtime
                        elif on_skip:
                            on_skip(os.path.join(d, entry.name), "not a regular file")
                    except OSError as e:
                        on_error(os.path.join(d, entry.name), e)
        except OSError as e:
            on_error(d, e)
            continue
        if on_dir:
            on_dir(d)


INSERT_FILE = ("INSERT OR IGNORE INTO files"
               "(src,parent,name,ext,size,mtime,kind,seen_run) "
               "VALUES(?,?,?,?,?,?,?,?)")


def phase_scan(mf: Manifest, args) -> None:
    mf.db.execute("DELETE FROM errors WHERE phase='scan'")
    log(f"[scan] walking {args.input}")
    out_real = os.path.realpath(args.output)
    run_id = datetime.now().strftime("%Y%m%d%H%M%S%f")
    n_new = n_seen = n_changed = n_err = n_skip = 0
    batch, touch = [], []

    mf.db.execute("CREATE TEMP TABLE IF NOT EXISTS scanned_dirs("
                  "parent TEXT PRIMARY KEY)")
    mf.db.execute("DELETE FROM scanned_dirs")

    def on_error(path, e):
        nonlocal n_err
        n_err += 1
        mf.error(None, "scan", path, e)

    def on_skip(path, why):
        nonlocal n_skip
        n_skip += 1
        mf.error(None, "scan-skipped", path, f"not indexed: {why}")

    def on_dir(d):
        mf.db.execute("INSERT OR IGNORE INTO scanned_dirs(parent) VALUES(?)", (d,))

    def flush():
        nonlocal n_new, n_skip
        if batch:
            try:
                mf.db.executemany(INSERT_FILE, batch)
            except (UnicodeEncodeError, sqlite3.Error):
                # A filename that is not valid UTF-8 cannot be bound by
                # sqlite3, and one of them in a batch of 5000 would otherwise
                # abort the entire scan -- the exact "aborts on the first
                # oddity" failure this tool is supposed to avoid.  Retry the
                # batch one row at a time so only the offending file is lost,
                # and say which one it was.
                for row in batch:
                    try:
                        mf.db.execute(INSERT_FILE, row)
                    except (UnicodeEncodeError, sqlite3.Error) as e:
                        n_new -= 1
                        n_skip += 1
                        mf.error(None, "scan-skipped",
                                 row[0].encode("utf-8", "replace").decode("utf-8"),
                                 f"filename cannot be indexed ({type(e).__name__}); "
                                 f"it is not valid UTF-8")
            batch.clear()
        if touch:
            mf.db.executemany("UPDATE files SET seen_run=? WHERE id=?", touch)
            touch.clear()
        mf.commit()

    existing = {}
    for r in mf.db.execute("SELECT id,src,size,mtime FROM files"):
        existing[r["src"]] = (r["id"], r["size"], r["mtime"])

    t0 = time.time()
    for parent, name, size, mtime in walk_tree(args.input, out_real, on_error,
                                               on_dir, on_skip):
        src = os.path.join(parent, name)
        n_seen += 1
        prev = existing.get(src)
        if prev and prev[1] == size and abs(prev[2] - mtime) < 1e-6:
            touch.append((run_id, prev[0]))
        elif prev:
            n_changed += 1
            mf.db.execute(
                "UPDATE files SET size=?,mtime=?,kind=?,ext=?,meta_done=0,ts=NULL,"
                "ts_source=NULL,partial=NULL,sha256=NULL,payload=NULL,action=NULL,"
                "dup_of=NULL,dup_tier=NULL,dest=NULL,pair_of=NULL,pkey=NULL,"
                "dhash=NULL,phash=NULL,"
                "seen_run=?,copied=0,verified=0 WHERE id=?",
                (size, mtime, classify(name), os.path.splitext(name)[1].lower(),
                 run_id, prev[0]))
        else:
            n_new += 1
            batch.append((src, parent, name, os.path.splitext(name)[1].lower(),
                          size, mtime, classify(name), run_id))
        if len(batch) >= 5000 or len(touch) >= 5000:
            flush()
            log(f"[scan] {n_seen:,} files seen ({time.time()-t0:.0f}s)")
    flush()

    # A file that vanished from the source must stop being treated as present:
    # left alone it stays action='copy', keeps a destination, and can even be
    # elected keeper over a file that still exists -- which would drop the real
    # copy in favour of one that is no longer there.  Only rows whose directory
    # was actually listed this run are swept, so a folder that errored is never
    # mistaken for a folder that was emptied.
    mf.db.execute("UPDATE files SET action=NULL WHERE action='missing' "
                  "AND seen_run=?", (run_id,))
    n_missing = mf.db.execute(
        "UPDATE files SET action='missing' WHERE (seen_run IS NULL OR seen_run<>?) "
        "AND parent IN (SELECT parent FROM scanned_dirs)", (run_id,)).rowcount
    mf.set("input_root", args.input)
    mf.set("run_id", run_id)
    mf.set("scanned_at", datetime.now().isoformat(timespec="seconds"))
    mf.commit()

    counts = dict(mf.db.execute(
        "SELECT kind, COUNT(*) FROM files WHERE action IS NOT 'missing' "
        "GROUP BY kind").fetchall())
    log(f"[scan] done in {time.time()-t0:.0f}s: {n_seen:,} files "
        f"({n_new:,} new, {n_changed:,} changed, {n_err:,} unreadable, "
        f"{n_skip:,} skipped)")
    if n_missing:
        log(f"[scan] {n_missing:,} previously-indexed files are gone from the "
            f"source and were dropped from the plan")
    log("[scan] " + ", ".join(f"{k}={v:,}" for k, v in sorted(counts.items())))


# --------------------------------------------------------------------------
# cheap tier-2 prefilter
#
# Two pictures can only be payload-identical if they have the same pixel
# dimensions AND the same compressed-payload length.  Both are readable from
# the file header alone, so this prunes the expensive full-file payload hash
# down to a handful of small candidate buckets.
# --------------------------------------------------------------------------
def jpeg_payload_len(path: str, size: int):
    """Distance from the first SOS to EOI, read from the header plus the tail.

    This has to agree with `jpeg_payload_hash`, which now stops at EOI: keying
    the prefilter on `size - sos` instead would put a padded copy in a different
    bucket from its original, and the two would never be compared at all.  The
    real EOI is at or very near the end of the file, so a single tail read finds
    it without giving up the "header-only" cost that makes the prefilter worth
    having.
    """
    try:
        with open(lp(path), "rb") as fh:
            data = fh.read(1 << 16)
            if data[:2] != b"\xff\xd8":
                return None
            i = 2
            sos = None
            while sos is None:
                if i + 4 > len(data):
                    more = fh.read(1 << 16)
                    if not more or len(data) > (4 << 20):
                        return None
                    data += more
                    continue
                if data[i] != 0xFF:
                    return None
                m = data[i + 1]
                if m == 0xFF:
                    i += 1
                    continue
                if m == 0xD8 or 0xD0 <= m <= 0xD7 or m == 0x01:
                    i += 2
                    continue
                if m == 0xDA:
                    sos = i
                    break
                seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
                if seglen < 2:
                    return None
                i += 2 + seglen

            tail_len = min(size, EDGE)
            fh.seek(size - tail_len)
            tail = fh.read(tail_len)
            k = tail.rfind(b"\xff\xd9")
            if k >= 0:
                eoi_end = size - tail_len + k + 2
                if eoi_end > sos:
                    return eoi_end - sos
            return size - sos            # no EOI in the tail; fall back
    except Exception:
        return None


def png_payload_len(path: str):
    try:
        total = 0
        with open(lp(path), "rb") as fh:
            if fh.read(8) != b"\x89PNG\r\n\x1a\n":
                return None
            while True:
                head = fh.read(8)
                if len(head) < 8:
                    return total or None
                length = struct.unpack(">I", head[:4])[0]
                ctype = head[4:8]
                if ctype == b"IDAT":
                    total += length
                if ctype == b"IEND":
                    return total or None
                fh.seek(length + 4, os.SEEK_CUR)
    except Exception:
        return None


def payload_prefilter_key(path: str, ext: str, size: int, w, h):
    if w is None or h is None:
        return None
    if ext in (".jpg", ".jpeg", ".jpe", ".jfif"):
        n = jpeg_payload_len(path, size)
    elif ext == ".png":
        n = png_payload_len(path)
    else:
        return None
    return None if n is None else f"{w}x{h}:{n}"


# --------------------------------------------------------------------------
# phase: plan
# --------------------------------------------------------------------------
def _meta_worker(row, ceiling, want_pkey):
    """Runs on a worker thread.  Pure reads, returns a row update."""
    src, ext, kind, size, mtime = row["src"], row["ext"], row["kind"], row["size"], row["mtime"]
    w = h = None
    exif_count = 0
    duration = None
    ts = None
    ts_source = "none"
    note = ""
    pkey = None
    err = None
    try:
        if kind == "picture":
            dto, dtc, w, h, exif_count, problem = read_image_meta(src, ext)
            if problem:
                err = f"could not decode (really {sniff_format(src)}): {problem}"
            dto, dtc = sane(dto, ceiling), sane(dtc, ceiling)
            # DateTimeOriginal is the shot date -- what Windows shows as
            # "Date taken".  It always wins; DateTimeDigitized / DateTime are
            # only a fallback, even when they are earlier.
            if dto:
                ts, ts_source = dto, "exif_original"
            elif dtc:
                ts, ts_source = dtc, "exif_create"
            else:
                note = "no usable EXIF date"
            if want_pkey:
                pkey = payload_prefilter_key(src, ext, size, w, h)
        elif kind == "video":
            vdt, duration = read_video_meta(src, ext)
            vdt = sane(vdt, ceiling)
            if vdt:
                ts, ts_source = vdt, "video_meta"
            else:
                note = "no usable container date"
        if ts is None and kind in ("picture", "video"):
            fdt = sane(date_from_name(os.path.basename(src)), ceiling)
            if fdt:
                ts, ts_source, note = fdt, "filename", ""
            else:
                note = (note + "; no date in filename").strip("; ")
        if ts is None and kind in ("picture", "video"):
            # A recovered or FAT-formatted drive can carry an mtime that is
            # negative or past the year 9999; fromtimestamp raises on those, and
            # letting it propagate would discard the date work already done
            # above along with the rest of the row's metadata.
            try:
                raw_mtime = datetime.fromtimestamp(mtime)
            except (OverflowError, OSError, ValueError):
                raw_mtime = None
            mdt = sane(raw_mtime, ceiling)
            if mdt:
                ts, ts_source, note = mdt, "fs_mtime", ""
            elif raw_mtime is None:
                note = (note + f"; filesystem date unreadable ({mtime})").strip("; ")
            else:
                note = (note + "; filesystem date out of range "
                        f"({raw_mtime:%Y-%m-%d})").strip("; ")
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    return (row["id"],
            ts.strftime("%Y-%m-%d %H:%M:%S") if ts else None,
            ts_source, note or None, w, h, exif_count, duration, pkey, err)


# Media that still exists in the source.  A row swept to action='missing' is
# excluded everywhere: it must not be hashed, deduped, elected keeper, or given
# a destination.  `IS NOT` is NULL-safe in SQLite, so unset actions still match.
LIVE_MEDIA = "kind IN ('picture','video') AND action IS NOT 'missing'"


def extract_metadata(mf: Manifest, args):
    mf.db.execute("DELETE FROM errors WHERE phase IN "
                  "('metadata','partial-hash','sha256','payload-hash')")
    rows = mf.db.execute(
        "SELECT id,src,dest,ext,kind,size,mtime FROM files "
        f"WHERE meta_done=0 AND {LIVE_MEDIA} ORDER BY id").fetchall()
    rows = [dict(r, src=bytes_path(r["src"], r["dest"], args.output))
            for r in rows]
    if not rows:
        log("[plan] metadata: nothing new to read")
        return
    ceiling = datetime.now() + timedelta(days=1)
    log(f"[plan] reading metadata for {len(rows):,} files "
        f"({args.workers} workers)")
    out = []
    problems = []
    by_id = {r["id"]: r["src"] for r in rows}
    # Absorb what the image libraries print on stderr from C.  It cannot be
    # attributed here -- fd 2 is process-wide and these run on `args.workers`
    # threads -- so it is counted rather than guessed at, and the per-file
    # truth comes from `problems` instead.
    tap = StderrTap(enabled=PROGRESS_JSON)
    with tap:
        for res in pmap(lambda r: _meta_worker(r, ceiling, True), rows,
                        args.workers, "metadata"):
            out.append(res)
            if res[-1]:
                problems.append((res[0], res[-1]))
            if len(out) >= 2000:
                _flush_meta(mf, out)
                out = []
        _flush_meta(mf, out)
        noise = tap.drain()
    _report_decode_problems(by_id, problems, noise)
    counts = mf.db.execute(
        f"SELECT ts_source, COUNT(*) FROM files WHERE {LIVE_MEDIA} "
        "GROUP BY ts_source ORDER BY 2 DESC").fetchall()
    log("[plan] date sources: " + ", ".join(f"{r[0]}={r[1]:,}" for r in counts))


def _report_decode_problems(by_id, problems, noise):
    """Say which files failed, and count what could not be pinned on one."""
    if problems:
        log(f"[plan] {len(problems):,} file(s) could not be decoded:")
        for fid, err in problems[:20]:
            log(f"        {by_id.get(fid, fid)}: {err}")
        if len(problems) > 20:
            log(f"        ... and {len(problems) - 20:,} more "
                f"(all of them in report_errors.csv)")
    if noise:
        tally = {}
        for line in noise:
            tally[line] = tally.get(line, 0) + 1
        log(f"[plan] {len(noise):,} decoder message(s) on stderr; these come "
            f"from inside the image libraries and cannot be tied to one file:")
        for line, n in sorted(tally.items(), key=lambda kv: -kv[1])[:10]:
            log(f"        {line}" + (f"   (x{n:,})" if n > 1 else ""))
        if len(tally) > 10:
            log(f"        ... and {len(tally) - 10:,} other message(s)")


def _flush_meta(mf: Manifest, out):
    for (fid, ts, src_, note, w, h, ec, dur, pkey, err) in out:
        mf.db.execute(
            "UPDATE files SET meta_done=1,ts=?,ts_source=?,ts_note=?,width=?,height=?,"
            "exif_count=?,duration=?,pkey=? WHERE id=?",
            (ts, src_, note, w, h, ec, dur, pkey, fid))
        if err:
            mf.error(fid, "metadata", "", err)
    mf.commit()


def compute_hashes(mf: Manifest, args):
    """Tier-1 (byte) hashing, pruned by size bucket, then partial hash."""
    shared_q = (f"SELECT size FROM files WHERE {LIVE_MEDIA} "
                "GROUP BY size HAVING COUNT(*) > 1")
    n_shared = mf.db.execute(f"SELECT COUNT(*) FROM ({shared_q})").fetchone()[0]
    total_files = mf.db.execute(
        f"SELECT COUNT(*) FROM files WHERE {LIVE_MEDIA}").fetchone()[0]
    if not n_shared:
        log("[plan] tier-1: every file has a unique size, no byte-hashing needed")
        return
    rows = mf.db.execute(
        f"SELECT id,src,dest,size FROM files WHERE {LIVE_MEDIA} "
        f"AND partial IS NULL AND size IN ({shared_q})").fetchall()
    log(f"[plan] tier-1: {n_shared:,} shared sizes cover "
        f"{len(rows):,} of {total_files:,} files - only these get read")

    def work(r):
        try:
            return r["id"], partial_hash_file(
                bytes_path(r["src"], r["dest"], args.output), r["size"]), None
        except Exception as e:
            return r["id"], None, f"{type(e).__name__}: {e}"

    done = 0
    for fid, ph, err in pmap(work, rows, args.workers, "partial-hash"):
        mf.db.execute("UPDATE files SET partial=? WHERE id=?", (ph, fid))
        if err:
            mf.error(fid, "partial-hash", "", err)
        done += 1
        if done % 2000 == 0:
            mf.commit()
    mf.commit()

    # only files whose partial fingerprint collides need a full read
    cand = mf.db.execute(
        f"SELECT id,src,dest,size FROM files WHERE {LIVE_MEDIA} AND sha256 IS NULL "
        "AND partial IS NOT NULL AND partial IN ("
        f"SELECT partial FROM files WHERE {LIVE_MEDIA} AND partial IS NOT NULL "
        "GROUP BY partial HAVING COUNT(*) > 1)").fetchall()
    log(f"[plan] tier-1: {len(cand):,} files need a full SHA-256")

    def full(r, tick):
        try:
            return r["id"], sha256_file(
                bytes_path(r["src"], r["dest"], args.output), tick), None
        except Exception as e:
            return r["id"], None, f"{type(e).__name__}: {e}"

    done = 0
    for fid, sh, err in pmap(full, cand, args.workers, "sha256",
                             weight=lambda r: r["size"]):
        mf.db.execute("UPDATE files SET sha256=? WHERE id=?", (sh, fid))
        if err:
            mf.error(fid, "sha256", "", err)
        done += 1
        if done % 1000 == 0:
            mf.commit()
    mf.commit()


def compute_payload_hashes(mf: Manifest, args):
    """Tier-2: metadata-stripped re-saves, pruned by the dimension+length key."""
    rows = mf.db.execute(
        f"SELECT id,src,dest,ext FROM files WHERE kind='picture' AND {LIVE_MEDIA} "
        "AND payload IS NULL AND pkey IS NOT NULL AND pkey IN ("
        f"SELECT pkey FROM files WHERE {LIVE_MEDIA} AND pkey IS NOT NULL "
        "GROUP BY pkey HAVING COUNT(*) > 1)").fetchall()
    if args.deep_pixel:
        extra = mf.db.execute(
            f"SELECT id,src,dest,ext FROM files WHERE kind='picture' AND {LIVE_MEDIA} "
            "AND payload IS NULL AND pkey IS NULL AND width IS NOT NULL").fetchall()
        rows = list(rows) + list(extra)
    if not rows:
        log("[plan] tier-2: no candidate re-saves to check")
        return
    log(f"[plan] tier-2: {len(rows):,} candidate files")

    def work(r):
        try:
            return r["id"], payload_hash_file(
                bytes_path(r["src"], r["dest"], args.output), r["ext"],
                args.deep_pixel), None
        except Exception as e:
            return r["id"], None, f"{type(e).__name__}: {e}"

    done = 0
    for fid, ph, err in pmap(work, rows, args.workers, "payload-hash"):
        mf.db.execute("UPDATE files SET payload=? WHERE id=?", (ph or "-", fid))
        if err:
            mf.error(fid, "payload-hash", "", err)
        done += 1
        if done % 1000 == 0:
            mf.commit()
    mf.commit()


# --------------------------------------------------------------------------
# duplicate clustering
# --------------------------------------------------------------------------
class UnionFind:
    def __init__(self):
        self.p = {}

    def find(self, x):
        p = self.p
        p.setdefault(x, x)
        root = x
        while p[root] != root:
            root = p[root]
        while p[x] != root:
            p[x], x = root, p[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def keeper_rank(r):
    """Lower sorts first = better keeper.  Dated always beats undated.

    EXIF richness outranks file size.  Every cluster this ranks is already
    pixel-identical, so size is not a proxy for quality here -- it only reflects
    how much metadata or trailing padding a copy carries.  Ranking by size first
    therefore elected the metadata-stripped or junk-padded re-save over the
    camera original, which is precisely backwards.
    """
    px = (r["width"] or 0) * (r["height"] or 0)
    return (0 if r["ts"] else 1, -px, -(r["exif_count"] or 0),
            -(r["size"] or 0), len(r["src"]), r["src"])


# "Backup", "PhotoBackup2019", "back-up", "Goa - Copy (2)", "Copy of Goa".  The
# short words count only when they stand alone: not "Copyright", "Photocopying".
BACKUP_FOLDER = re.compile(
    r"backup|(?<![a-z])(?:back[ _-]up|bak|bkp|copy|copies|duplicates?)s?(?![a-z])",
    re.IGNORECASE)


def backup_folders(rel_dir):
    """How many folders of a path are named like a backup or a copy."""
    return sum(1 for p in rel_dir.split("/") if BACKUP_FOLDER.search(p))


def keeper_order(input_root, keep_folders):
    """The sort key that elects a keeper, for the layout in use.

    With the original folders kept, the keeper also decides which folder the
    picture is found in, so between copies of equal quality one outside a
    backup-style folder wins.  One already in the library comes before even
    that: electing its twin instead would copy the same picture again.
    """
    if not keep_folders:
        return keeper_rank

    def rank(r):
        *quality, length, src = keeper_rank(r)
        rel_dir = keep_rel_dir(r["parent"], input_root) or ""
        return (*quality, 0 if r["copied"] else 1,
                backup_folders(rel_dir), length, src)
    return rank


def _fetch_ids(mf, ids, cols):
    """SELECT `cols` for an arbitrary number of ids, in safe-sized batches.

    A folder copied hundreds of times produces a single huge cluster, and
    interpolating every id into one `IN (...)` blows SQLite's expression-tree
    limit -- which would abort the whole plan at the worst possible moment.
    """
    out = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        out.extend(mf.db.execute(
            f"SELECT {cols} FROM files WHERE id IN "
            f"({','.join('?' * len(chunk))})", chunk).fetchall())
    return out


# --------------------------------------------------------------------------
# tier 3 at plan time: same name AND same look
#
# A resized or recompressed copy shares no bytes with its original, so tiers 1
# and 2 cannot see it, and collapsing on looks alone is not safe: two frames of
# a burst look as alike as a picture and its re-save.  The file name is the
# missing evidence.  A copy that went through a messenger, a cloud export or
# "save as" usually keeps its name, or keeps it with something bolted on --
# "IMG_1234 (1).jpg", "IMG_1234_a1b2c3.jpg", "Copy of IMG_1234.jpg".  So only
# pictures whose names match are fingerprinted here, which also keeps this
# cheap: the rest of the library is never decoded.
# --------------------------------------------------------------------------
NAME_MATCH_MIN = 4          # characters a name needs before it can be "part of" another
NAME_MATCH_FANOUT = 50      # a name found inside more names than this is generic
NAME_MATCH_TOKENS = 12      # names with more parts than this are not taken apart

_NAME_TOKEN = re.compile(r"[^\W_]+")


def name_key(name: str) -> tuple:
    """A file name reduced to its words and numbers, in order.

    Case, extension and punctuation are dropped, so "IMG_1234.JPG",
    "img-1234.jpeg" and "IMG 1234.png" are all the same name.
    """
    return tuple(_NAME_TOKEN.findall(os.path.splitext(name)[0].lower()))


def name_match_groups(named):
    """Yield (ids, other_ids) for every set of files whose names match.

    `named` is an iterable of (id, name).  `other_ids` is None for files that
    share one name -- every pair among `ids` is a candidate -- and otherwise
    the files whose longer name contains the shorter name of `ids`, where each
    of `ids` is a candidate against each of `other_ids`.

    Containment is by whole words and numbers, never by characters: "IMG_1"
    is part of "IMG_1 (2)" but not of "IMG_12", which is a different picture.
    A name too short to mean anything, or found inside so many others that it
    is plainly generic ("img", "photo"), links nothing.
    """
    by_key = {}
    for fid, name in named:
        key = name_key(name)
        if key:
            by_key.setdefault(key, []).append(fid)

    for key in sorted(by_key):
        if len(by_key[key]) > 1:
            yield by_key[key], None

    inside = {}
    for key in by_key:
        n = len(key)
        if n < 2 or n > NAME_MATCH_TOKENS:
            continue
        for i in range(n):
            for j in range(i + 1, n + 1):
                part = key[i:j]
                if (j - i < n and part in by_key
                        and sum(map(len, part)) >= NAME_MATCH_MIN):
                    inside.setdefault(part, set()).add(key)
    for part in sorted(inside):
        if len(inside[part]) <= NAME_MATCH_FANOUT:
            for key in sorted(inside[part]):
                yield by_key[part], by_key[key]


def _looks_same(a, b, distance) -> bool:
    """Whether two fingerprinted rows are the same picture.

    Stricter than the near-duplicates report, because this one acts: *both*
    hashes must agree, not either.  And two pictures that each carry their own
    capture time and disagree about it were taken at different moments, however
    alike they look -- that is what separates a burst from a re-save.
    """
    if (a["ts_source"] == "exif_original" and b["ts_source"] == "exif_original"
            and a["ts"] != b["ts"]):
        return False
    ar, br = a["w"] / a["h"], b["w"] / b["h"]
    if abs(ar - br) / max(ar, br) > 0.01:
        return False
    return max(bin(a["dh"] ^ b["dh"]).count("1"),
               bin(a["ph"] ^ b["ph"]).count("1")) <= distance


def match_names(mf: Manifest, args, uf: UnionFind):
    """Pairs of same-named pictures that also look the same.

    `uf` holds what tiers 1 and 2 already merged; names whose files are all one
    cluster there have nothing left to settle and are not decoded.
    """
    if getattr(args, "no_name_match", False):
        log("[plan] tier-3: name matching disabled")
        return []
    if not (HAVE_PIL and HAVE_IMAGEHASH):
        log("[plan] tier-3: needs Pillow and imagehash installed - skipping")
        return []

    rows = {}
    for r in mf.db.execute(
            "SELECT id,src,dest,name,ext,width,height,ts,ts_source,dhash,phash "
            f"FROM files WHERE kind='picture' AND {LIVE_MEDIA}"):
        if r["ext"] in PLAIN_PICTURE_EXTS:
            rows[r["id"]] = r

    def settled(ids):
        roots = {uf.find(i) if i in uf.p else ("alone", i) for i in ids}
        return len(roots) == 1

    groups = []
    for ids, others in name_match_groups(
            (i, r["name"]) for i, r in rows.items()):
        if not settled(ids + (others or [])):
            groups.append((ids, others))
    if not groups:
        log("[plan] tier-3: no same-named pictures left to compare")
        return []

    wanted = {i for ids, others in groups for i in ids + (others or [])}
    todo = [rows[i] for i in sorted(wanted) if rows[i]["dhash"] is None]
    log(f"[plan] tier-3: {len(wanted):,} same-named pictures to compare, "
        f"{len(todo):,} to fingerprint")
    by_src = {bytes_path(r["src"], r["dest"], args.output): r["id"]
              for r in todo}
    fresh = {}
    done = 0
    for path, dh, ph, _w, _h, err in pmap(
            _hash_one, list(by_src), args.workers, "look-alikes"):
        # '-' records "tried and could not", so an undecodable file is not
        # decoded again on every plan.
        fresh[by_src[path]] = (dh or "-", ph or "-")
        mf.db.execute("UPDATE files SET dhash=?, phash=? WHERE id=?",
                      (dh or "-", ph or "-", by_src[path]))
        done += 1
        if done % 2000 == 0:
            mf.commit()
    mf.commit()

    prints = {}
    for i in wanted:
        r = rows[i]
        dh, ph = fresh.get(i, (r["dhash"], r["phash"]))
        if (not dh or not ph or dh == "-" or ph == "-"
                or not r["width"] or not r["height"]):
            continue
        prints[i] = {"dh": int(dh, 16), "ph": int(ph, 16), "w": r["width"],
                     "h": r["height"], "ts": r["ts"], "ts_source": r["ts_source"]}

    pairs = []
    for ids, others in groups:
        if others is None:
            cand = ((a, b) for n, a in enumerate(ids) for b in ids[n + 1:])
        else:
            cand = ((a, b) for a in ids for b in others)
        for a, b in cand:
            if (a in prints and b in prints
                    and _looks_same(prints[a], prints[b], args.distance)):
                pairs.append((a, b))
    log(f"[plan] tier-3: {len(pairs):,} same-named pairs look the same")
    return pairs


def dedup(mf: Manifest, args):
    uf = UnionFind()
    exact = {}          # id -> True when it was joined by a byte-identical hash
    for col in ("sha256", "payload"):
        q = (f"SELECT {col} AS k, GROUP_CONCAT(id) AS ids FROM files "
             f"WHERE {col} IS NOT NULL AND {col} <> '-' AND {LIVE_MEDIA} "
             f"GROUP BY {col} HAVING COUNT(*) > 1")
        for r in mf.db.execute(q):
            ids = [int(x) for x in r["ids"].split(",")]
            for other in ids[1:]:
                uf.union(ids[0], other)
            if col == "sha256":
                # Remember the byte-identical relation itself.  Deriving the
                # tier later by comparing each loser to the elected keeper
                # mislabels every tier-1 pair whenever the keeper happened to
                # reach the cluster through a payload match instead.
                for i in ids:
                    exact.setdefault(r["k"], []).append(i)

    sha_group = {}
    for k, ids in exact.items():
        for i in ids:
            sha_group[i] = k

    # Tier 3 joins clusters that tiers 1 and 2 left apart.  Where each file
    # stood before that is kept, because it is what says which tier a loser
    # was really matched by.
    soft = match_names(mf, args, uf)
    exact_root = {node: uf.find(node) for node in list(uf.p)}
    for a, b in soft:
        uf.union(a, b)

    clusters = {}
    for node in list(uf.p):
        clusters.setdefault(uf.find(node), []).append(node)

    order = keeper_order(mf.get("input_root", args.input),
                         getattr(args, "keep_folders", False))
    mf.db.execute(f"UPDATE files SET action='copy',dup_of=NULL,dup_tier=NULL "
                  f"WHERE {LIVE_MEDIA}")
    n_dups = n_t1 = n_t3 = 0
    bytes_saved = 0
    for members in clusters.values():
        if len(members) < 2:
            continue
        rows = sorted(
            _fetch_ids(mf, members,
                       "id,src,parent,ts,size,width,height,exif_count,sha256,"
                       "payload,copied"),
            key=order)
        keeper = rows[0]
        for loser in rows[1:]:
            same_bytes = (sha_group.get(loser["id"]) is not None
                          and sha_group.get(loser["id"]) == sha_group.get(keeper["id"]))
            same_image = (exact_root.get(loser["id"]) is not None
                          and exact_root.get(loser["id"])
                          == exact_root.get(keeper["id"]))
            tier = 1 if same_bytes else 2 if same_image else 3
            n_t1 += tier == 1
            n_t3 += tier == 3
            mf.db.execute(
                "UPDATE files SET action='dup',dup_of=?,dup_tier=? WHERE id=?",
                (keeper["id"], tier, loser["id"]))
            n_dups += 1
            bytes_saved += loser["size"] or 0
    mf.commit()
    log(f"[plan] duplicates: {n_dups:,} files collapsed "
        f"({n_t1:,} byte-identical, {n_dups - n_t1 - n_t3:,} re-saved, "
        f"{n_t3:,} same-named look-alikes) "
        f"({bytes_saved / 2**30:.1f} GiB not copied)")


# --------------------------------------------------------------------------
# live photo pairing
# --------------------------------------------------------------------------
def pair_live_photos(mf: Manifest, args):
    if args.no_live_pairs:
        log("[plan] live-photo pairing disabled")
        return
    mf.db.execute("UPDATE files SET pair_of=NULL")
    rows = mf.db.execute(
        "SELECT id,parent,name,kind,ts,duration FROM files "
        "WHERE action='copy' ORDER BY parent,name").fetchall()
    # (action='copy' already excludes 'missing' and 'dup')
    by_dir = {}
    for r in rows:
        by_dir.setdefault(r["parent"], []).append(r)
    n = 0
    for members in by_dir.values():
        stills = {}
        for r in members:
            if r["kind"] == "picture":
                stills.setdefault(os.path.splitext(r["name"])[0].lower(), r)
        for r in members:
            if r["kind"] != "video":
                continue
            d = r["duration"]
            if d is None or d > LIVE_PHOTO_MAX_SECONDS:
                continue
            still = stills.get(os.path.splitext(r["name"])[0].lower())
            if still is None:
                continue
            mf.db.execute("UPDATE files SET pair_of=? WHERE id=?", (still["id"], r["id"]))
            mf.db.execute("UPDATE files SET pair_of=? WHERE id=?", (r["id"], still["id"]))
            n += 1
    mf.commit()
    log(f"[plan] live-photo pairs kept together: {n:,}")


# --------------------------------------------------------------------------
# unclassified folder naming (stable across runs)
# --------------------------------------------------------------------------
class FolderNamer:
    def __init__(self, mf: Manifest, input_root: str):
        self.mf = mf
        self.input_root = os.path.normpath(input_root)
        self.assigned = {r["src_dir"]: r["folder_name"]
                         for r in mf.db.execute("SELECT src_dir,folder_name FROM folders")}
        self.taken = {v.lower() for v in self.assigned.values()}

    def name_for(self, src_dir: str) -> str:
        if src_dir in self.assigned:
            return self.assigned[src_dir]
        if os.path.normcase(os.path.normpath(src_dir)) == os.path.normcase(self.input_root):
            base = "_root"
        else:
            base = sanitize_component(os.path.basename(os.path.normpath(src_dir)), "_unnamed")
        name = base
        if name.lower() in self.taken:
            # a different source folder already owns this name; disambiguate
            # with a hash of the full source path so the suffix is stable.
            name = f"{base}_{hash6(os.path.normcase(os.path.normpath(src_dir)))}"
            while name.lower() in self.taken:
                name += "_x"
        self.assigned[src_dir] = name
        self.taken.add(name.lower())
        self.mf.db.execute(
            "INSERT OR REPLACE INTO folders(src_dir,folder_name) VALUES(?,?)",
            (src_dir, name))
        return name


# --------------------------------------------------------------------------
# destination assignment
# --------------------------------------------------------------------------
def keep_rel_dir(src_dir: str, input_root: str) -> str | None:
    """`src_dir` relative to Source, as a library folder: "" for Source itself,
    None when it is not inside Source at all."""
    try:
        rel = os.path.relpath(src_dir, input_root)
    except ValueError:                  # another drive
        return None
    parts = rel.split(os.sep)
    if parts[0] == os.pardir:
        return None
    return "/".join(sanitize_component(p) for p in parts if p != os.curdir)


def assign_destinations(mf: Manifest, args):
    keep = getattr(args, "keep_folders", False)
    # Remembered because `apply` may have to place a file too, when a keeper
    # fails, and has to follow the plan it is carrying out.
    mf.set("layout", "folders" if keep else "dates")
    input_root = mf.get("input_root", args.input)
    namer = FolderNamer(mf, input_root)
    pair_info = {}
    for r in mf.db.execute(
            "SELECT id,pair_of,ts,parent FROM files WHERE pair_of IS NOT NULL"):
        pair_info[r["id"]] = r
    taken = {}          # lowercased relative path -> (sha256|None, src, file_id)
    n = pinned = 0

    # Names already on disk are immovable.  Destinations are re-derived from
    # scratch on every plan, so once the source changes -- a file deleted, a
    # duplicate cluster electing a new keeper -- an unpinned rerun can hand a
    # copied file's name to different content and overwrite it.  Claiming those
    # paths first makes every later assignment route around them instead.
    for r in mf.db.execute("SELECT id,src,dest,sha256 FROM files "
                           "WHERE copied=1 AND dest IS NOT NULL"):
        taken[r["dest"].lower()] = (r["sha256"], r["src"], r["id"])
        pinned += 1

    rows = mf.db.execute(
        "SELECT id,src,parent,name,ext,kind,ts,sha256,size,pair_of,copied,dest "
        "FROM files WHERE action='copy' ORDER BY src").fetchall()

    for r in progress(rows, total=len(rows), desc="destinations"):
        if r["copied"] and r["dest"]:
            n += 1
            continue                     # already written; keep the name it has
        kind = r["kind"]
        ts = r["ts"]
        src_dir = r["parent"]
        if kind == "video" and r["pair_of"]:
            still = pair_info.get(r["pair_of"])
            if still is not None:
                # keep the Live Photo halves together
                ts = still["ts"] or ts
                src_dir = still["parent"]

        rel_dir = keep_rel_dir(src_dir, input_root) if keep else None
        if rel_dir is not None:
            pass
        elif ts:
            rel_dir = f"{ts[0:4]}/{ts[5:7]}"
        else:
            rel_dir = f"unclassified/{namer.name_for(src_dir)}"

        stem, ext = os.path.splitext(sanitize_component(r["name"], "unnamed"))
        rel = _place(taken, rel_dir, stem, ext, args.output, mf, r)
        mf.db.execute("UPDATE files SET dest=? WHERE id=?", (rel, r["id"]))
        n += 1
        if n % 5000 == 0:
            mf.commit()
    mf.commit()
    _assign_sidecars(mf, taken, args)
    mf.db.execute("UPDATE files SET action='ignore' WHERE kind='other'")
    mf.commit()
    log(f"[plan] destinations assigned for {n:,} files"
        + (f" ({pinned:,} already on disk, names kept)" if pinned else ""))


MAX_PLACE_ATTEMPTS = 64
# A kept folder can be so deep that the path budget leaves no room for a name.
# The name is never cut below this; lp() is what makes the longer path work.
MIN_STEM = 16


def _sha_for(mf, file_id, src, known):
    """Full SHA-256 for a row, computed and persisted on demand."""
    if known:
        return known
    try:
        s = sha256_file(src)
    except Exception:
        return None
    if file_id is not None:
        mf.db.execute("UPDATE files SET sha256=? WHERE id=?", (s, file_id))
    return s


def _place(taken, rel_dir, stem, ext, out_root, mf, row):
    """Pick a non-colliding relative path inside rel_dir.

    `taken` maps a lowercased relative path to (sha256|None, src, file_id).

    Two rules matter here.  First, two files may share a destination only when a
    *full* SHA-256 proves they are the same bytes -- the old code accepted a
    partial fingerprint, which reads 64 KB from each end, so two files agreeing
    there and differing in the middle were handed one path and one overwrote the
    other.  Second, the length budget reserves the collision suffix before
    truncating the stem: truncating the suffix away regenerated the incumbent's
    name on every retry, and the loop span forever.
    """
    prefix = f"{rel_dir}/" if rel_dir else ""       # "" is the library root

    def build(s, suffix=""):
        tail = f"{suffix}{ext}"
        over = len(os.path.join(
            out_root, f"{prefix}{s}{tail}".replace("/", os.sep))) - MAX_DEST_PATH
        if over > 0:
            s = s[:max(MIN_STEM, len(s) - over)].rstrip()
        return f"{prefix}{s}{tail}"

    rel = build(stem)
    key = rel.lower()
    prev = taken.get(key)
    if prev is None:
        taken[key] = (row["sha256"], row["src"], row["id"])
        return rel

    mine = _sha_for(mf, row["id"], row["src"], row["sha256"])
    theirs = _sha_for(mf, prev[2], prev[1], prev[0])
    if mine is not None and mine == theirs:
        # provably the same bytes under the same name: one path is enough
        taken[key] = (mine, prev[1], prev[2])
        return rel

    # Different content, or identity we cannot prove.  Either way, give this
    # file its own name, derived from content so reruns reproduce it exactly.
    suffix = "_" + (mine[:6] if mine else hash6(row["src"]))
    for i in range(MAX_PLACE_ATTEMPTS):
        cand = build(stem, suffix if i == 0 else f"{suffix}_{i + 1}")
        k = cand.lower()
        held = taken.get(k)
        if held is None:
            taken[k] = (mine, row["src"], row["id"])
            return cand
        if mine is not None and held[0] == mine:
            return cand
    raise RuntimeError(
        f"no free destination name in {rel_dir} for {row['src']} "
        f"after {MAX_PLACE_ATTEMPTS} attempts")


def _assign_sidecars(mf: Manifest, taken, args):
    """XMP/AAE/THM follow their parent file, renamed in lockstep."""
    mf.db.execute("UPDATE files SET action=NULL,dest=NULL WHERE kind='sidecar' "
                  "AND copied=0")
    for r in mf.db.execute("SELECT id,src,dest,sha256 FROM files "
                           "WHERE kind='sidecar' AND copied=1 AND dest IS NOT NULL"):
        taken.setdefault(r["dest"].lower(), (r["sha256"], r["src"], r["id"]))
        mf.db.execute("UPDATE files SET action='sidecar' WHERE id=?", (r["id"],))
    sidecars = mf.db.execute(
        "SELECT id,src,parent,name,ext FROM files "
        "WHERE kind='sidecar' AND copied=0").fetchall()
    if not sidecars:
        return
    parents = {}
    for r in mf.db.execute(
            "SELECT id,parent,name,dest FROM files WHERE dest IS NOT NULL"):
        parents.setdefault(r["parent"], {})[
            os.path.splitext(r["name"])[0].lower()] = r["dest"]
    # A sidecar whose parent lost the dedup election should follow the copy that
    # won, not be discarded: an .xmp holds crop, rating and keyword edits that
    # exist nowhere else, and dropping it loses that work even though the image
    # it describes is still in the library.
    dropped = {}
    for r in mf.db.execute(
            "SELECT d.parent, d.name, k.dest FROM files d JOIN files k "
            "ON k.id = d.dup_of WHERE d.action='dup' AND k.dest IS NOT NULL"):
        dropped.setdefault(r["parent"], {})[
            os.path.splitext(r["name"])[0].lower()] = r["dest"]
    n = matched = followed = 0
    for r in sidecars:
        n += 1
        stem = os.path.splitext(r["name"])[0].lower()
        dest_parent = parents.get(r["parent"], {}).get(stem)
        if not dest_parent:
            dest_parent = dropped.get(r["parent"], {}).get(stem)
            if dest_parent:
                followed += 1
        if not dest_parent:
            mf.db.execute("UPDATE files SET action='orphan' WHERE id=?", (r["id"],))
            continue
        base, _ = os.path.splitext(dest_parent)
        rel = base + r["ext"]
        if rel.lower() in taken:
            rel = f"{base}_{hash6(r['src'])}{r['ext']}"
            for i in range(2, MAX_PLACE_ATTEMPTS):
                if rel.lower() not in taken:
                    break
                rel = f"{base}_{hash6(r['src'])}_{i}{r['ext']}"
            else:
                mf.db.execute("UPDATE files SET action='orphan' WHERE id=?",
                              (r["id"],))
                mf.error(r["id"], "plan", r["src"],
                         "no free sidecar destination name")
                continue
        taken[rel.lower()] = (None, r["src"], r["id"])
        mf.db.execute("UPDATE files SET action='sidecar',dest=? WHERE id=?",
                      (rel, r["id"]))
        matched += 1
    mf.commit()
    log(f"[plan] sidecars: {matched:,} of {n:,} matched to a kept file"
        + (f" ({followed:,} followed their parent's duplicate)" if followed else ""))


# --------------------------------------------------------------------------
# phase: apply
# --------------------------------------------------------------------------
def copy_and_hash(src: str, dst: str, tick=None) -> str:
    """Copy src to dst via a temporary name, returning the source's SHA-256.

    Writing straight to the final path means an interruption mid-copy leaves a
    truncated file sitting in the library under a name that looks finished.
    The temp-then-rename makes the destination appear only once it is whole.
    """
    tmp = dst + ".part"
    h = hashlib.sha256()
    try:
        with open(lp(src), "rb") as fi, open(lp(tmp), "wb") as fo:
            while True:
                b = fi.read(CHUNK)
                if not b:
                    break
                h.update(b)
                fo.write(b)
                if tick:
                    tick(len(b))
            fo.flush()
            os.fsync(fo.fileno())
        try:
            shutil.copystat(lp(src), lp(tmp), follow_symlinks=False)
        except OSError:
            pass            # timestamps are not worth failing a good copy over
        os.replace(lp(tmp), lp(dst))
    except BaseException:
        try:
            os.remove(lp(tmp))
        except OSError:
            pass
        raise
    return h.hexdigest()


def _copy_rows(mf: Manifest, args, rows, made, desc="copy"):
    """Copy a batch of planned rows.  Returns (ok, failed)."""
    # Verifying reads every byte back, so it is half the work of the phase.
    passes = 2 if args.verify else 1

    def work(r, tick):
        if is_device_src(r["src"]):
            # Its only copy is the library one; there is nothing to copy from.
            return r["id"], None, None, "imported from a device: no source to copy"
        dst = os.path.join(args.output, r["dest"].replace("/", os.sep))
        d = os.path.dirname(dst)
        if d not in made:
            try:
                os.makedirs(lp(d), exist_ok=True)
                made.add(d)
            except FileExistsError:
                made.add(d)
            except Exception as e:
                return r["id"], None, None, f"mkdir: {e}"
        try:
            src_sha = copy_and_hash(r["src"], dst, tick)
        except Exception as e:
            return r["id"], None, None, f"copy: {type(e).__name__}: {e}"
        if args.verify:
            try:
                dst_sha = sha256_file(dst, tick)
            except Exception as e:
                return r["id"], src_sha, None, f"verify-read: {e}"
            if dst_sha != src_sha:
                try:
                    os.remove(lp(dst))
                except Exception:
                    pass
                return r["id"], src_sha, None, "verify: hash mismatch after copy"
            return r["id"], src_sha, 1, None
        return r["id"], src_sha, 0, None

    ok = failed = done = 0
    for fid, sha, verified, err in pmap(work, rows, args.workers, desc,
                                        weight=lambda r: (r["size"] or 0) * passes):
        if err:
            mf.error(fid, "apply", "", err)
            failed += 1
        else:
            mf.db.execute(
                "UPDATE files SET copied=1,verified=?,sha256=COALESCE(sha256,?) "
                "WHERE id=?", (verified or 0, sha, fid))
            ok += 1
        done += 1
        if done % 500 == 0:
            mf.commit()
    mf.commit()
    return ok, failed


def _promote_failed_keepers(mf: Manifest, args):
    """Re-elect a keeper for every duplicate cluster whose keeper did not copy.

    A duplicate is not copied because its keeper carries the content instead.
    If that keeper then fails -- unreadable sector, permission error, drive
    going away mid-run -- the content is in the output tree nowhere at all, and
    the only trace is one line in report_errors.csv.  Promoting a surviving
    member of the cluster is what keeps "duplicates were collapsed" from
    quietly meaning "those files were lost".

    The failed keeper steps down at the same moment, becoming a duplicate of
    the file promoted in its place.  Left as a keeper it stayed planned and
    uncopied, so the next apply -- once the drive was back, say -- copied it as
    well, and the library ended up holding both halves of a duplicate pair.
    """
    # excluded=0 on both halves: a keeper the user held back has not failed,
    # and promoting its duplicate would copy the same picture they just refused.
    failed = mf.db.execute(
        "SELECT id,dest FROM files WHERE action='copy' AND copied=0 "
        "AND dest IS NOT NULL AND excluded=0 AND id IN (SELECT dup_of FROM files "
        "WHERE action='dup' AND dup_of IS NOT NULL)").fetchall()
    if not failed:
        return []

    taken = {}
    for r in mf.db.execute("SELECT dest,sha256,src,id FROM files "
                           "WHERE dest IS NOT NULL"):
        taken[r["dest"].lower()] = (r["sha256"], r["src"], r["id"])

    keep = mf.get("layout") == "folders"
    order = keeper_order(mf.get("input_root", ""), keep)
    promoted = []
    for k in failed:
        # A member that has itself already failed this run is not a
        # candidate: when two copies are both unreadable, promoting each in
        # turn only retries the same two failures until the rounds run out.
        members = mf.db.execute(
            "SELECT id,src,parent,name,ext,ts,size,width,height,exif_count,"
            "sha256,dup_tier,copied,dest FROM files "
            "WHERE action='dup' AND dup_of=? "
            "AND excluded=0 "
            "AND id NOT IN (SELECT file_id FROM errors WHERE phase='apply' "
            "AND file_id IS NOT NULL)",
            (k["id"],)).fetchall()
        if not members:
            continue
        members = sorted(members, key=order)
        # A member already in the library (one imported from a device) is the
        # best possible replacement: the content is there, under its own name.
        in_library = [m for m in members if m["copied"] and m["dest"]]
        new_keeper = in_library[0] if in_library else members[0]
        if in_library:
            mf.db.execute("UPDATE files SET action='copy',dup_of=NULL,"
                          "dup_tier=NULL WHERE id=?", (new_keeper["id"],))
            mf.db.execute("UPDATE files SET dup_of=? WHERE action='dup' "
                          "AND dup_of=?", (new_keeper["id"], k["id"]))
            mf.db.execute("UPDATE files SET action='dup',dup_of=?,dup_tier=?,"
                          "dest=NULL WHERE id=?",
                          (new_keeper["id"], new_keeper["dup_tier"], k["id"]))
            continue
        # The failed keeper never wrote its file, so the name it was holding
        # is free again -- and is usually the very one its replacement wants.
        held = taken.get(k["dest"].lower())
        if held is not None and held[2] == k["id"]:
            del taken[k["dest"].lower()]
        # A duplicate belongs exactly where its keeper was going: same content,
        # so the same date bucket and the same unclassified folder mapping.
        # Unless folders are kept: then it stays in the one it was found in.
        rel_dir = (keep_rel_dir(new_keeper["parent"], mf.get("input_root", ""))
                   if keep else None)
        if rel_dir is None:
            rel_dir = os.path.dirname(k["dest"])
        stem, ext = os.path.splitext(sanitize_component(new_keeper["name"], "unnamed"))
        try:
            rel = _place(taken, rel_dir, stem, ext, args.output, mf, new_keeper)
        except RuntimeError as e:
            mf.error(new_keeper["id"], "apply-promote", new_keeper["src"], e)
            continue
        mf.db.execute("UPDATE files SET action='copy',dup_of=NULL,dup_tier=NULL,"
                      "dest=? WHERE id=?", (rel, new_keeper["id"]))
        # Everything that was behind the failed keeper -- including members
        # skipped above -- now stands behind the new one, and so does the
        # failed keeper itself, on the same footing its replacement had.
        mf.db.execute("UPDATE files SET dup_of=? WHERE action='dup' AND dup_of=?",
                      (new_keeper["id"], k["id"]))
        mf.db.execute("UPDATE files SET action='dup',dup_of=?,dup_tier=?,"
                      "dest=NULL WHERE id=?",
                      (new_keeper["id"], new_keeper["dup_tier"], k["id"]))
        promoted.append(new_keeper["id"])
    mf.commit()
    return promoted


def phase_apply(mf: Manifest, args):
    mf.db.execute("DELETE FROM errors WHERE phase LIKE 'apply%' "
                  "OR phase LIKE 'verify%' OR phase='copy'")
    rows = mf.db.execute(
        "SELECT id,src,dest,size,sha256 FROM files "
        "WHERE action IN ('copy','sidecar') AND copied=0 AND dest IS NOT NULL "
        "AND excluded=0 ORDER BY dest").fetchall()
    total_bytes = sum(r["size"] or 0 for r in rows)
    log(f"[apply] {len(rows):,} files to copy, {total_bytes / 2**30:.1f} GiB")
    if not rows:
        return
    try:
        free = shutil.disk_usage(lp(args.output)).free
        log(f"[apply] destination free space: {free / 2**30:.1f} GiB")
        if free < total_bytes * 1.02:
            log("[apply] ABORT: not enough free space on the destination.")
            sys.exit(2)
    except Exception as e:
        log(f"[apply] warning: could not check free space ({e})")

    if not args.apply:
        log("[apply] DRY RUN - nothing written.  Re-run with --apply to copy.")
        for r in rows[:20]:
            log(f"         {r['src']}  ->  {r['dest']}")
        if len(rows) > 20:
            log(f"         ... and {len(rows) - 20:,} more (see report_plan.csv)")
        return

    made = set()
    ok, failed = _copy_rows(mf, args, rows, made)

    # A promoted keeper can itself fail, so keep going until a round promotes
    # nothing.  The bound is belt-and-braces: each round strictly shrinks the
    # pool of uncopied duplicates.
    for _ in range(8):
        promoted = _promote_failed_keepers(mf, args)
        if not promoted:
            break
        extra = _fetch_ids(mf, promoted, "id,src,dest,size,sha256")
        extra = [r for r in extra if r["dest"]]
        log(f"[apply] {len(extra):,} duplicate(s) promoted after their keeper "
            f"failed to copy - copying those instead")
        o2, f2 = _copy_rows(mf, args, extra, made, "promoted")
        ok += o2
        failed += f2

    log(f"[apply] copied {ok:,} files, {failed:,} failed"
        + (" (all verified)" if args.verify and not failed else ""))


# --------------------------------------------------------------------------
# phase: near-dupes  (report only, never deletes)
# --------------------------------------------------------------------------
def _hash_one(path):
    try:
        with Image.open(lp(path)) as im:
            w, h = im.size
            try:
                im.draft("L", (64, 64))     # 1/8-scale DCT decode for JPEG
            except Exception:
                pass
            im = im.convert("L")
            return path, str(imagehash.dhash(im)), str(imagehash.phash(im)), w, h, None
    except Exception as e:
        return path, None, None, None, None, f"{type(e).__name__}: {e}"


def phase_near_dupes(mf: Manifest, args):
    if not (HAVE_PIL and HAVE_IMAGEHASH):
        log("[near-dupes] needs Pillow and imagehash installed - skipping")
        return
    root = args.output
    log(f"[near-dupes] scanning {root}")
    todo = []
    have = {r["path"] for r in mf.db.execute("SELECT path FROM nd")}
    for parent, dirs, files in os.walk(root):
        for name in files:
            if os.path.splitext(name)[1].lower() in PLAIN_PICTURE_EXTS:
                fp = os.path.join(parent, name)
                if fp not in have:
                    todo.append(fp)
    log(f"[near-dupes] {len(todo):,} new pictures to fingerprint")
    done = 0
    for path, dh, ph, w, h, err in pmap(_hash_one, todo, args.workers, "phash"):
        if err:
            mf.error(None, "near-dupes", path, err)
        else:
            mf.db.execute(
                "INSERT OR REPLACE INTO nd(path,dhash,phash,w,h) VALUES(?,?,?,?,?)",
                (path, dh, ph, w, h))
        done += 1
        if done % 2000 == 0:
            mf.commit()
    mf.commit()

    # Both hashes are required: a row with one of them missing (an older
    # manifest, or a partial write) would crash the band index on None.
    rows = mf.db.execute(
        "SELECT path,dhash,phash,w,h FROM nd "
        "WHERE dhash IS NOT NULL AND phash IS NOT NULL "
        "AND w IS NOT NULL AND h IS NOT NULL AND h > 0 AND w > 0").fetchall()
    log(f"[near-dupes] clustering {len(rows):,} fingerprints "
        f"(distance <= {args.distance})")

    # Parse each hash once.  The old code re-parsed both hex strings on every
    # comparison, which on a large library is the dominant cost of this phase.
    dh_bits = [imagehash.hex_to_hash(r["dhash"]) for r in rows]
    ph_bits = [imagehash.hex_to_hash(r["phash"]) for r in rows]
    aspect = [r["w"] / r["h"] for r in rows]

    def bands(hexstr):
        return [(i, hexstr[i * 2:i * 2 + 2]) for i in range(8)]

    index = {}
    for i, r in enumerate(rows):
        for col in ("dhash", "phash"):
            for b in bands(r[col]):
                index.setdefault((col, b), []).append(i)

    uf = UnionFind()
    checked = set()
    for members in index.values():
        if len(members) < 2 or len(members) > 400:
            continue
        for a in range(len(members)):
            ia = members[a]
            for b in range(a + 1, len(members)):
                ib = members[b]
                pair = (ia, ib) if ia < ib else (ib, ia)
                if pair in checked or uf.find(ia) == uf.find(ib):
                    continue
                checked.add(pair)
                ar, br = aspect[ia], aspect[ib]
                if abs(ar - br) / max(ar, br) > 0.01:
                    continue
                if min(dh_bits[ia] - dh_bits[ib],
                       ph_bits[ia] - ph_bits[ib]) <= args.distance:
                    uf.union(ia, ib)

    clusters = {}
    for node in list(uf.p):
        clusters.setdefault(uf.find(node), []).append(node)
    clusters = [c for c in clusters.values() if len(c) > 1]
    clusters.sort(key=len, reverse=True)

    # Record the clustering alongside the fingerprints, so the gallery's Near
    # duplicates view is a index seek over `nd` rather than a re-run of this
    # phase or a parse of the CSV.  Cleared first: a file that was in a cluster
    # last time and is not in one now must not keep the old membership.
    mf.db.execute("UPDATE nd SET cluster=NULL, cluster_size=NULL "
                  "WHERE cluster IS NOT NULL")
    mf.db.executemany(
        "UPDATE nd SET cluster=?, cluster_size=? WHERE path=?",
        [(cid, len(members), rows[i]["path"])
         for cid, members in enumerate(clusters, 1) for i in members])
    mf.commit()

    out = os.path.join(root, "report_near_duplicates.csv")
    with open(lp(out), "w", newline="", encoding="utf-8-sig") as fh:
        wcsv = csv.writer(fh)
        wcsv.writerow(["cluster", "cluster_size", "path", "width", "height",
                       "megapixels", "size_bytes"])
        for cid, members in enumerate(clusters, 1):
            for i in members:
                r = rows[i]
                try:
                    sz = os.path.getsize(lp(r["path"]))
                except Exception:
                    sz = ""
                wcsv.writerow([cid, len(members), r["path"], r["w"], r["h"],
                               round((r["w"] or 0) * (r["h"] or 0) / 1e6, 2), sz])
    log(f"[near-dupes] {len(clusters):,} clusters covering "
        f"{sum(len(c) for c in clusters):,} files -> {out}")


# --------------------------------------------------------------------------
# audit - every media file must be accounted for
# --------------------------------------------------------------------------
def phase_audit(mf: Manifest, args, check_disk=True):
    """Assert that no picture or video fell through the cracks.

    Every media row must land in exactly one accounted-for state.  Without this
    the tool's central claim -- nothing is silently dropped -- rests on the
    absence of evidence rather than on a check.  Anything unaccounted for is
    written to report_audit.csv and forces a non-zero exit.
    """
    db = mf.db
    findings = []

    # Disk checks only mean something once something has been written.  On a
    # planned-but-not-applied output every duplicate would otherwise be reported
    # as "keeper never copied", which is true but is just a description of a dry
    # run, not a problem to act on.
    if check_disk and not db.execute(
            "SELECT COUNT(*) FROM files WHERE copied=1").fetchone()[0]:
        check_disk = False
        log("[audit] nothing has been copied yet - checking the plan only")

    def add(reason, rows):
        for r in rows:
            findings.append((reason, r["src"], r["dest"] if "dest" in r.keys()
                             else "", r["action"] or ""))

    add("planned to copy but never given a destination", db.execute(
        f"SELECT src,dest,action FROM files WHERE action='copy' AND dest IS NULL"))
    add("media file with no action assigned (plan did not run or was interrupted)",
        db.execute(f"SELECT src,dest,action FROM files WHERE {LIVE_MEDIA} "
                   "AND action IS NULL"))
    add("marked duplicate of a row that is not being kept", db.execute(
        "SELECT d.src,d.dest,d.action FROM files d LEFT JOIN files k "
        "ON k.id=d.dup_of WHERE d.action='dup' AND "
        "(k.id IS NULL OR k.action NOT IN ('copy','sidecar'))"))
    add("marked duplicate of itself", db.execute(
        "SELECT src,dest,action FROM files WHERE action='dup' AND dup_of=id"))
    add("two files share one destination", db.execute(
        "SELECT src,dest,action FROM files WHERE dest IN "
        "(SELECT dest FROM files WHERE dest IS NOT NULL "
        " GROUP BY LOWER(dest) HAVING COUNT(*)>1)"))

    if check_disk:
        missing_on_disk = []
        wrong_size = []
        for r in db.execute("SELECT id,src,dest,action,size FROM files "
                            "WHERE copied=1 AND dest IS NOT NULL"):
            full = os.path.join(args.output, r["dest"].replace("/", os.sep))
            try:
                got = os.path.getsize(lp(full))
            except OSError:
                missing_on_disk.append(r)
                continue
            if r["action"] != "sidecar" and r["size"] and got != r["size"]:
                wrong_size.append(r)
        # A file imported straight from a device has no copy in Source to
        # restore it from.  Clearing its copied flag would only turn it into a
        # copy that can never run.  Instead it is reported, marked gone, and
        # struck from the import ledger -- so importing from the device again
        # does bring it back rather than skipping it as already checked.
        # A device file that is still there but a different size has been
        # edited or replaced in place.  It stays tracked -- releasing it would
        # leave a real file in the library that nothing knows about -- and is
        # only reported.
        from_device = [r for r in missing_on_disk if is_device_src(r["src"])]
        changed_device = [r for r in wrong_size if is_device_src(r["src"])]
        missing_on_disk = [r for r in missing_on_disk
                           if not is_device_src(r["src"])]
        wrong_size = [r for r in wrong_size if not is_device_src(r["src"])]
        add("recorded as copied but absent from the output tree", missing_on_disk)
        add("recorded as copied but wrong size on disk", wrong_size)
        add("imported from a device and missing from the library - "
            "import from the device again to restore it", from_device)
        add("imported from a device and changed in the library since "
            "(edited or replaced?) - check it", changed_device)
        for r in from_device:
            # and gives up its name, which the restored copy will want
            db.execute("UPDATE files SET action='missing',copied=0,verified=0,"
                       "dest=NULL WHERE id=?", (r["id"],))
            db.execute("DELETE FROM imported WHERE file_id=?", (r["id"],))
        if from_device:
            mf.commit()
        # Clear the copied flag so the next apply restores them.  Detecting that
        # a file is gone and then leaving it gone makes the audit a bystander;
        # the source is read-only, so re-copying is always safe.
        stale = [(r["id"],) for r in missing_on_disk + wrong_size]
        if stale:
            db.executemany("UPDATE files SET copied=0,verified=0 WHERE id=?", stale)
            mf.commit()
            log(f"[audit] {len(stale):,} file(s) marked for re-copy; "
                f"re-run `apply --apply` to restore them")
        # A keeper the user held back is not a fault, and every finding here
        # forces a non-zero exit -- so an exclusion must not read as one.
        add("duplicate whose keeper was never actually copied", db.execute(
            "SELECT d.src,d.dest,d.action FROM files d JOIN files k "
            "ON k.id=d.dup_of WHERE d.action='dup' AND k.copied=0 "
            "AND k.excluded=0"))

    out = os.path.join(args.output, "report_audit.csv")
    with open(lp(out), "w", newline="", encoding="utf-8-sig") as fh:
        c = csv.writer(fh)
        c.writerow(["problem", "source", "destination", "action"])
        for row in findings:
            c.writerow(list(row))

    n_media = db.execute(f"SELECT COUNT(*) FROM files WHERE {LIVE_MEDIA}").fetchone()[0]
    if findings:
        log(f"[audit] {len(findings):,} of {n_media:,} media files are NOT "
            f"accounted for -> {out}")
        for reason, cnt in sorted(
                {f[0]: sum(1 for g in findings if g[0] == f[0])
                 for f in findings}.items(), key=lambda kv: -kv[1]):
            log(f"        {cnt:>9,}  {reason}")
    else:
        log(f"[audit] all {n_media:,} media files accounted for")
    return len(findings)


# --------------------------------------------------------------------------
# reports
# --------------------------------------------------------------------------
def write_reports(mf: Manifest, args):
    out = args.output
    db = mf.db

    def w(name):
        return open(lp(os.path.join(out, name)), "w", newline="",
                    encoding="utf-8-sig")

    with w("report_plan.csv") as fh:
        c = csv.writer(fh)
        c.writerow(["action", "source", "destination", "kind", "timestamp",
                    "date_source", "excluded"])
        for r in db.execute(
                "SELECT action,src,dest,kind,ts,ts_source,excluded FROM files "
                "WHERE action IN ('copy','sidecar') ORDER BY dest"):
            c.writerow([r[0], r[1], r[2], r[3], r[4] or "", r[5] or "", r[6]])

    with w("report_duplicates.csv") as fh:
        c = csv.writer(fh)
        c.writerow(["tier", "dropped_file", "size_bytes", "kept_file",
                    "kept_destination"])
        for r in db.execute(
                "SELECT d.dup_tier, d.src, d.size, k.src, k.dest FROM files d "
                "JOIN files k ON k.id = d.dup_of WHERE d.action='dup' "
                "ORDER BY d.dup_tier, k.src"):
            c.writerow(list(r))

    with w("report_unclassified.csv") as fh:
        c = csv.writer(fh)
        c.writerow(["source", "destination", "unclassified_folder",
                    "original_folder", "why_no_date", "kind"])
        folders = {r["src_dir"]: r["folder_name"]
                   for r in db.execute("SELECT src_dir,folder_name FROM folders")}
        for r in db.execute(
                "SELECT src,dest,parent,ts_note,kind FROM files "
                "WHERE action='copy' AND ts IS NULL ORDER BY dest"):
            c.writerow([r[0], r[1], folders.get(r[2], ""), r[2],
                        r[3] or "no date found", r[4]])

    # Everything the tool declines to copy.  These were counted in the summary
    # but appeared in no report, so "nothing is silently discarded" was not
    # actually true of the files most likely to need a second look.
    with w("report_other.csv") as fh:
        c = csv.writer(fh)
        c.writerow(["reason", "source", "size_bytes", "kind"])
        for r in db.execute(
                "SELECT src,size,kind,name FROM files "
                "WHERE action='ignore' ORDER BY src"):
            reason = ("known junk file" if r["name"].lower() in JUNK_NAMES
                      else "not a recognised picture or video")
            c.writerow([reason, r["src"], r["size"], r["kind"]])
        for r in db.execute(
                "SELECT src,size,kind FROM files WHERE action='orphan' ORDER BY src"):
            c.writerow(["sidecar with no kept parent file", r["src"],
                        r["size"], r["kind"]])
        for r in db.execute(
                "SELECT src,size,kind FROM files WHERE action='missing' ORDER BY src"):
            c.writerow(["indexed previously, now gone from the source", r["src"],
                        r["size"], r["kind"]])

    with w("report_errors.csv") as fh:
        c = csv.writer(fh)
        c.writerow(["phase", "path", "message"])
        for r in db.execute(
                "SELECT e.phase, COALESCE(NULLIF(e.path,''), f.src), e.message "
                "FROM errors e LEFT JOIN files f ON f.id = e.file_id "
                "ORDER BY e.phase"):
            c.writerow(list(r))

    one = lambda q: db.execute(q).fetchone()[0]
    total = one("SELECT COUNT(*) FROM files")
    n_copy = one("SELECT COUNT(*) FROM files WHERE action='copy'")
    n_side = one("SELECT COUNT(*) FROM files WHERE action='sidecar'")
    n_dup = one("SELECT COUNT(*) FROM files WHERE action='dup'")
    n_ign = one("SELECT COUNT(*) FROM files WHERE action='ignore'")
    n_orph = one("SELECT COUNT(*) FROM files WHERE action='orphan'")
    n_miss = one("SELECT COUNT(*) FROM files WHERE action='missing'")
    n_unc = one("SELECT COUNT(*) FROM files WHERE action='copy' AND ts IS NULL")
    n_err = one("SELECT COUNT(*) FROM errors")
    saved = one("SELECT COALESCE(SUM(size),0) FROM files WHERE action='dup'")
    tocopy = one("SELECT COALESCE(SUM(size),0) FROM files "
                 "WHERE action IN ('copy','sidecar')")
    copied = one("SELECT COUNT(*) FROM files WHERE copied=1")
    keep = mf.get("layout") == "folders"
    undated = "no usable date" if keep else "undated -> unclassified"

    lines = [
        f"photo_consolidate {VERSION}",
        f"generated       {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"input           {mf.get('input_root', args.input)}",
        f"output          {out}",
        "",
        f"files scanned            {total:>12,}",
        f"  to copy                {n_copy:>12,}",
        f"  sidecars following     {n_side:>12,}",
        f"  duplicates dropped     {n_dup:>12,}   ({saved / 2**30:.1f} GiB not copied)",
        f"  non-media ignored      {n_ign:>12,}",
        f"  orphan sidecars        {n_orph:>12,}",
        f"  gone from source       {n_miss:>12,}",
        f"  errors logged          {n_err:>12,}",
        "",
        f"bytes to write           {tocopy / 2**30:>12.1f} GiB",
        f"files already copied     {copied:>12,}",
        f"{undated:<24} {n_unc:>12,}",
        "",
        "date source breakdown",
    ]
    for r in db.execute("SELECT COALESCE(ts_source,'-'), COUNT(*) FROM files "
                        "WHERE action='copy' GROUP BY 1 ORDER BY 2 DESC"):
        lines.append(f"  {r[0]:<16} {r[1]:>12,}")
    lines += ["", "files per year"]
    for r in db.execute("SELECT substr(ts,1,4), COUNT(*) FROM files "
                        "WHERE action='copy' AND ts IS NOT NULL "
                        "GROUP BY 1 ORDER BY 1"):
        lines.append(f"  {r[0]:<16} {r[1]:>12,}")
    if keep:
        lines += ["", "folders with the most undated files"]
        worst = ("SELECT parent, COUNT(*) FROM files "
                 "WHERE action='copy' AND ts IS NULL "
                 "GROUP BY 1 ORDER BY 2 DESC LIMIT 25")
    else:
        lines += ["", "largest unclassified folders"]
        worst = ("SELECT fo.folder_name, COUNT(*) FROM files f "
                 "JOIN folders fo ON fo.src_dir = f.parent "
                 "WHERE f.action='copy' AND f.ts IS NULL "
                 "GROUP BY 1 ORDER BY 2 DESC LIMIT 25")
    for r in db.execute(worst):
        lines.append(f"  {r[0]:<40} {r[1]:>10,}")

    text = "\n".join(lines) + "\n"
    with open(lp(os.path.join(out, "report_summary.txt")), "w",
              encoding="utf-8") as fh:
        fh.write(text)
    log("")
    log(text)
    log(f"[report] written to {out}")


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------
def manifest_summary(mf: Manifest) -> dict:
    """The report_summary.txt numbers as data, for the UI's plan preview.

    Kept beside the reports so a change to one is an obvious prompt to change
    the other; the UI must never show a different total from the CSVs.
    """
    one = lambda q: mf.db.execute(q).fetchone()[0]      # noqa: E731
    return {
        "layout": mf.get("layout", "dates"),
        "scanned": one("SELECT COUNT(*) FROM files"),
        "to_copy": one("SELECT COUNT(*) FROM files WHERE action='copy'"),
        "sidecars": one("SELECT COUNT(*) FROM files WHERE action='sidecar'"),
        "duplicates": one("SELECT COUNT(*) FROM files WHERE action='dup'"),
        "ignored": one("SELECT COUNT(*) FROM files WHERE action='ignore'"),
        "orphans": one("SELECT COUNT(*) FROM files WHERE action='orphan'"),
        "missing": one("SELECT COUNT(*) FROM files WHERE action='missing'"),
        "unclassified": one("SELECT COUNT(*) FROM files "
                            "WHERE action='copy' AND ts IS NULL"),
        "copied": one("SELECT COUNT(*) FROM files WHERE copied=1"),
        "saved_bytes": one("SELECT COALESCE(SUM(size),0) FROM files "
                           "WHERE action='dup'"),
        "write_bytes": one("SELECT COALESCE(SUM(size),0) FROM files "
                           "WHERE action IN ('copy','sidecar') AND copied=0 "
                           "AND excluded=0"),
        "excluded": one("SELECT COUNT(*) FROM files "
                        "WHERE action IN ('copy','sidecar') AND excluded=1"),
    }


def validate_roots(args, require_input=True):
    if require_input and not os.path.isdir(lp(args.input)):
        log(f"ERROR: input directory does not exist: {args.input}")
        sys.exit(2)
    inp = os.path.normcase(os.path.realpath(args.input))
    os.makedirs(lp(args.output), exist_ok=True)
    outp = os.path.normcase(os.path.realpath(args.output))
    if inp == outp:
        log("ERROR: input and output are the same directory.")
        sys.exit(2)
    if outp.startswith(inp + os.sep):
        log("ERROR: output is inside input.  Choose a separate destination "
            "(ideally a different physical drive).")
        sys.exit(2)
    if inp.startswith(outp + os.sep):
        log("ERROR: input is inside output.")
        sys.exit(2)


def report_env():
    missing = []
    if not HAVE_PIL:
        missing.append("Pillow (no EXIF dates, no image dimensions)")
    if not HAVE_HEIF:
        missing.append("pillow-heif (HEIC dates still work via the built-in "
                       "reader; this only adds HEIC pixel access for "
                       "near-dupe detection)")
    if not HAVE_EXIFREAD:
        missing.append("exifread (RAW files fall back to filename dates)")
    if not HAVE_IMAGEHASH:
        missing.append("imagehash (near-dupes command unavailable)")
    if missing:
        log("[env] optional dependencies missing:")
        for m in missing:
            log(f"      - {m}")
        log("      pip install -r requirements.txt")


def build_parser():
    p = argparse.ArgumentParser(
        prog="photo_consolidate",
        description="Consolidate a photo/video backup into a YYYY/MM tree, or "
                    "into its original folders, with global deduplication.  "
                    "Source is never modified.")
    p.add_argument("command",
                   choices=["scan", "plan", "apply", "run", "audit", "near-dupes",
                            "import"],
                   help="scan: index the source.  plan: dates, hashes, dedup, "
                        "destinations.  apply: copy (needs --apply).  "
                        "run: scan+plan+apply.  audit: verify every media file "
                        "is accounted for.  near-dupes: report on the output.  "
                        "import: copy new photos from a phone, camera or card.")
    p.add_argument("-i", "--input", help="source directory (read-only)")
    p.add_argument("-o", "--output", required=True, help="destination directory")
    p.add_argument("--apply", action="store_true",
                   help="actually write files (default is a dry run)")
    p.add_argument("--workers", type=int, default=2,
                   help="parallel readers (default 2; raise for SSDs)")
    p.add_argument("--no-verify", action="store_true",
                   help="skip re-reading each copied file to verify its hash")
    p.add_argument("--deep-pixel", action="store_true",
                   help="tier-2: fully decode non-JPEG/PNG pictures too (slow)")
    p.add_argument("--no-live-pairs", action="store_true",
                   help="do not keep Live Photo video halves with their stills")
    p.add_argument("--keep-folders", action="store_true",
                   help="keep the folders files were found in, instead of "
                        "sorting them into YYYY/MM (plan, run and import)")
    p.add_argument("--recheck", action="store_true",
                   help="discard every cached hash and recompute from scratch")
    p.add_argument("--progress-json", action="store_true",
                   help="emit machine-readable JSON-lines progress on stdout "
                        "instead of human-readable text (used by the UI)")
    p.add_argument("--no-name-match", action="store_true",
                   help="tier-3: do not collapse same-named pictures that "
                        "also look the same")
    p.add_argument("--distance", type=int, default=8,
                   help="tier-3 and near-dupes: max perceptual hash distance "
                        "(default 8)")
    g = p.add_argument_group("import")
    g.add_argument("--device-id", default="",
                   help="Windows portable-device id; leave out when "
                        "--device-path is an ordinary folder (an SD card)")
    g.add_argument("--device-path", default="",
                   help="folder on the device, e.g. 'Internal Storage/DCIM'")
    g.add_argument("--device-name", default="",
                   help="name used for Source/<name>/ and the import ledger")
    g.add_argument("--to-source", action="store_true",
                   help="add new files to Source, keeping the device's folders")
    g.add_argument("--source-subdir", default="",
                   help="folder inside Source that --to-source copies into "
                        "(default: Source/<device name>)")
    g.add_argument("--flat", action="store_true",
                   help="with --to-source, put every file straight in the "
                        "import folder, without the device's subfolders")
    g.add_argument("--to-library", action="store_true",
                   help="add new files to the library, sorted into YYYY/MM "
                        "(or, with --keep-folders, in the device's folders)")
    p.add_argument("--version", action="version", version=VERSION)
    return p


def main(argv=None):
    global PROGRESS_JSON
    args = build_parser().parse_args(argv)
    PROGRESS_JSON = args.progress_json
    args.verify = not args.no_verify
    args.workers = max(1, args.workers)
    # Which commands read the source.  audit and near-dupes work on the output
    # alone; apply only reads the source for files it still has to copy, so
    # its check waits until the manifest says whether there are any.
    standalone = args.command in ("near-dupes", "audit")
    needs_source = args.command in ("scan", "plan", "run")
    args.output = os.path.abspath(args.output)
    if args.command == "import":
        if args.input:
            args.input = os.path.abspath(args.input)
        report_env()
        # Run as a script this module is __main__, and device_import's
        # `import photo_consolidate` would load a second copy whose globals
        # (PROGRESS_JSON above all) were never set.  Hand it this one.
        sys.modules.setdefault("photo_consolidate", sys.modules[__name__])
        import device_import
        return device_import.main(args)
    if needs_source and not args.input:
        log(f"ERROR: --input is required for '{args.command}'.")
        sys.exit(2)
    if args.input:
        args.input = os.path.abspath(args.input)
    if not needs_source and not os.path.isfile(
            lp(os.path.join(args.output, MANIFEST_NAME))):
        log(f"ERROR: no library at {args.output} - run 'scan' and 'plan' "
            f"(or 'run') first.")
        sys.exit(2)
    report_env()

    if standalone:
        mf = Manifest(args.output)
        try:
            if args.command == "near-dupes":
                phase_near_dupes(mf, args)
                return 0
            return 1 if phase_audit(mf, args) else 0
        finally:
            mf.close()

    if args.command == "apply":
        peek = Manifest(args.output)
        try:
            if not args.input:
                args.input = peek.get("input_root")
            to_copy = peek.db.execute(
                "SELECT COUNT(*) FROM files WHERE copied=0 "
                "AND action IN ('copy','sidecar') AND dest IS NOT NULL "
                "AND excluded=0").fetchone()[0]
        finally:
            peek.close()
        if to_copy and not (args.input and os.path.isdir(lp(args.input))):
            log(f"ERROR: {to_copy:,} files still to copy, but the source "
                f"directory is not available: {args.input or '(unknown)'}")
            sys.exit(2)
        if args.input:
            validate_roots(args, require_input=False)
    else:
        validate_roots(args)
    mf = Manifest(args.output)
    mf.set("version", VERSION)
    mf.set("output_root", args.output)
    if args.recheck:
        log("[manifest] --recheck: discarding every cached hash")
        mf.recheck()
    t0 = time.time()
    n_err = n_audit = 0
    try:
        if args.command in ("scan", "run"):
            phase_scan(mf, args)
        if args.command in ("plan", "run"):
            extract_metadata(mf, args)
            compute_hashes(mf, args)
            compute_payload_hashes(mf, args)
            dedup(mf, args)
            pair_live_photos(mf, args)
            assign_destinations(mf, args)
            write_reports(mf, args)
            n_audit = phase_audit(mf, args, check_disk=False)
        if args.command in ("apply", "run"):
            phase_apply(mf, args)
            if args.apply:
                n_audit = phase_audit(mf, args)
                # phase_audit clears the copied flag on anything damaged or
                # missing from the output; one more pass puts those back.
                if mf.db.execute("SELECT COUNT(*) FROM files WHERE copied=0 "
                                 "AND action IN ('copy','sidecar') "
                                 "AND dest IS NOT NULL "
                                 "AND excluded=0").fetchone()[0]:
                    log("[apply] repairing output files that were missing or "
                        "damaged")
                    phase_apply(mf, args)
                    n_audit = phase_audit(mf, args)
                write_reports(mf, args)
        n_err = mf.db.execute("SELECT COUNT(*) FROM errors").fetchone()[0]
        summary = manifest_summary(mf)
    finally:
        mf.close()
    log(f"[done] {args.command} in {time.time() - t0:.0f}s"
        + (f" - {n_err:,} errors logged, see report_errors.csv" if n_err else "")
        + (f" - {n_audit:,} files unaccounted for, see report_audit.csv"
           if n_audit else ""))
    if PROGRESS_JSON:
        emit({"t": "done", "phase": args.command, "applied": bool(args.apply),
              "seconds": round(time.time() - t0, 1), "errors": n_err,
              "unaccounted": n_audit, **summary})
    return 1 if (n_err or n_audit) else 0


if __name__ == "__main__":
    sys.exit(main())
