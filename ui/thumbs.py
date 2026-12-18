"""On-demand thumbnail cache.

Generating thumbnails runs at roughly 28 images/second per thread even with a
scaled decode, so a 500k-file library is about 40 minutes of CPU.  Pre-building
that is neither fast enough to wait for nor worth doing, since a user only ever
looks at a few hundred at a time.  The grid therefore asks for exactly what
scrolls into view and the results are cached on disk.
"""
from __future__ import annotations

import hashlib
import io
import os
import threading

from photo_consolidate import (HEIF_EXTS, PLAIN_PICTURE_EXTS, RAW_EXTS,
                               VIDEO_DECODE_TIMEOUT, VIDEO_EXTS,
                               call_with_timeout, has_video_track, lp)
from ui import config

try:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = None
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass

try:
    import rawpy
    HAVE_RAWPY = True
except Exception:
    HAVE_RAWPY = False

# cv2 belongs to the classifier's dependency set; video thumbnails are a bonus,
# never a requirement, so the UI must work without it.
try:
    import cv2
    HAVE_CV2 = True
except Exception:
    HAVE_CV2 = False

JPEG_EXTS = {".jpg", ".jpeg", ".jpe", ".jfif"}
BROKEN = b"BROKEN"
_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def cache_key(path: str, size: int) -> str:
    """Cache identity includes mtime and byte size.

    Keying on the path alone would keep serving a stale thumbnail after a file
    is edited or replaced, which on this tool's own output is not hypothetical:
    apply rewrites files in place when repairing a damaged copy.
    """
    try:
        st = os.stat(lp(path))
        stamp = f"{path}|{st.st_mtime_ns}|{st.st_size}|{size}"
    except OSError:
        stamp = f"{path}|missing|{size}"
    return hashlib.sha1(stamp.encode("utf-8", "surrogateescape")).hexdigest()


def cache_path(key: str) -> str:
    d = os.path.join(config.thumb_dir(), key[:2])
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, key + ".jpg")


def _open_scaled(path: str, ext: str, size: int):
    """Smallest acceptable decode of `path`, as a PIL image."""
    if ext in JPEG_EXTS or ext in PLAIN_PICTURE_EXTS or ext in HEIF_EXTS:
        im = Image.open(lp(path))
        try:
            # Ask libjpeg for a scaled DCT decode - roughly twice as fast as a
            # full decode, the same trick the near-dupes phase uses.
            im.draft("RGB", (size, size))
        except Exception:
            pass
        return im

    if ext in RAW_EXTS:
        # A RAW's embedded JPEG preview is orders of magnitude cheaper than
        # demosaicing the sensor data, and it is what the camera itself shows.
        try:
            im = Image.open(lp(path))
            im.draft("RGB", (size, size))
            return im
        except Exception:
            pass
        if HAVE_RAWPY:
            with rawpy.imread(lp(path)) as raw:
                try:
                    thumb = raw.extract_thumb()
                    if thumb.format == rawpy.ThumbFormat.JPEG:
                        return Image.open(io.BytesIO(thumb.data))
                    return Image.fromarray(thumb.data)
                except Exception:
                    return Image.fromarray(raw.postprocess(half_size=True))
    raise ValueError(f"no decoder for {ext}")


def _video_frame(path: str, timeout: float = VIDEO_DECODE_TIMEOUT):
    """One frame a quarter of the way into `path`.

    Guarded the same way the classifier guards its own sampling, and for a
    sharper reason: this runs on a request thread.  A decoder that parks on a
    file with no frame to give holds that thread, and the per-file lock in
    render(), for as long as the server lives -- so the grid stops answering
    and every later request for the same file queues up behind the first.
    """
    if not HAVE_CV2:
        raise ValueError("cv2 not installed")
    if has_video_track(path, os.path.splitext(path)[1].lower()) is False:
        raise ValueError("no video track")
    ok, frame = call_with_timeout(lambda: _grab_frame(path), timeout)
    if not ok:
        raise ValueError(f"decoder stalled past {timeout:.0f}s")
    if frame is None:
        raise ValueError("no frame")
    return frame


def _grab_frame(path: str):
    """Runs on a thread that may be abandoned mid-call; returns None on fail."""
    cap = cv2.VideoCapture(str(path))
    try:
        if not cap.isOpened():
            return None
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        if total > 0 and fps > 0:
            cap.set(cv2.CAP_PROP_POS_MSEC, (total / fps * 1000.0) * 0.25)
        ok, frame = cap.read()
        if not ok or frame is None:
            return None
        return Image.fromarray(frame[:, :, ::-1])
    finally:
        cap.release()


def render(path: str, size: int = 256) -> bytes | None:
    """Thumbnail bytes for `path`, or None if it cannot be rendered.

    Failures are cached too: a corrupt file on a backup drive would otherwise be
    re-decoded on every scroll past it.
    """
    if not HAVE_PIL:
        return None
    key = cache_key(path, size)
    cp = cache_path(key)
    try:
        with open(cp, "rb") as fh:
            data = fh.read()
        return None if data == BROKEN else data
    except OSError:
        pass

    with _locks_guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        try:                                    # another thread may have won
            with open(cp, "rb") as fh:
                data = fh.read()
            return None if data == BROKEN else data
        except OSError:
            pass
        ext = os.path.splitext(path)[1].lower()
        data = BROKEN
        try:
            im = _video_frame(path) if ext in VIDEO_EXTS else _open_scaled(path, ext, size)
            with im:
                im = ImageOps.exif_transpose(im) or im
                im = im.convert("RGB")
                im.thumbnail((size, size), Image.Resampling.BILINEAR)
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=82, optimize=False)
                data = buf.getvalue()
        except Exception:
            data = BROKEN
        tmp = cp + ".tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, cp)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
        with _locks_guard:
            _locks.pop(key, None)
        return None if data == BROKEN else data


def clear() -> int:
    """Delete every cached thumbnail; returns how many files went."""
    n = 0
    root = config.thumb_dir()
    for parent, _dirs, files in os.walk(root):
        for name in files:
            try:
                os.remove(os.path.join(parent, name))
                n += 1
            except OSError:
                pass
    return n
