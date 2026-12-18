"""Where an import reads from: a phone, a camera, or a plain folder.

Every device looks the same to the importer -- a walk that lists files without
reading them, and an open that streams one.  A phone needs the Windows Portable
Devices API for both (see device_wpd.py); an SD card or a camera mounted as a
drive is just a folder, and that is also what the tests use.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import BinaryIO, Iterator


class DeviceUnavailable(Exception):
    """The device cannot be reached, with what the person can do about it."""

    @classmethod
    def for_device(cls, name: str, detail: str = ""):
        msg = (f"Can't reach {name or 'the device'}. Connect it, unlock it, and "
               f"on an iPhone tap \"Trust\" when it asks about this computer.")
        return cls(msg + (f" ({detail})" if detail else ""))


@dataclass(frozen=True)
class DeviceFile:
    object_id: str       # how the device addresses it (a path, or a WPD id)
    persistent_id: str   # stable across connections; keys the import ledger
    rel_path: str        # posix-style, relative to the chosen device folder
    size: int
    mtime: float


class FolderDevice:
    """A folder standing in for a device: an SD card, a mounted camera."""

    def __init__(self, root: str, name: str):
        self.root = os.path.abspath(root)
        self.name = name

    def walk(self) -> Iterator[DeviceFile]:
        stack = [(self.root, "")]
        while stack:
            path, rel = stack.pop()
            try:
                entries = list(os.scandir(path))
            except OSError:
                continue
            for e in sorted(entries, key=lambda e: e.name):
                child_rel = f"{rel}/{e.name}" if rel else e.name
                try:
                    if e.is_symlink() or getattr(e, "is_junction", lambda: False)():
                        continue        # never followed, as in the scan
                    if e.is_dir(follow_symlinks=False):
                        stack.append((e.path, child_rel))
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        yield DeviceFile(e.path, child_rel, child_rel,
                                         st.st_size, st.st_mtime)
                except OSError:
                    continue

    def open(self, f: DeviceFile) -> BinaryIO:
        return open(f.object_id, "rb")


def open_device(device_id: str, device_path: str, name: str):
    """A device by its settings: no id means device_path is a folder."""
    if not device_id:
        return FolderDevice(device_path, name)
    import device_wpd
    return device_wpd.WpdDevice(device_id, device_path, name)
