"""Phones and cameras over USB, through Windows Portable Devices (WPD).

A phone plugged into Windows gets no drive letter: it is a "portable device",
reachable only through this API.  Everything here is Windows-only and imported
lazily, so the rest of the tool runs anywhere without it.

The generated comtypes wrappers mis-declare several WPD out-parameters (string
arrays, the friendly-name buffer, the stream read), so those few calls are made
with explicit ctypes buffers.  Everything that crosses into the importer is a
plain DeviceFile and a file-like reader.
"""
from __future__ import annotations

import ctypes
import sys
from datetime import datetime, timedelta, timezone

from device_source import DeviceFile, DeviceUnavailable  # noqa: F401

DEVICE_OBJECT_ID = "DEVICE"
STGM_READ = 0
READ_CHUNK = 1 << 20
WALK_BATCH = 64

_OBJECT_FMTID = "{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}"
_RESOURCE_FMTID = "{E81E79BE-34F0-41BF-B53F-F1A06AE87842}"
_PIDS = {"parent": 3, "name": 4, "persistent_id": 5, "content_type": 7,
         "size": 11, "original_name": 12, "created": 18, "modified": 19}
_FOLDER = "{27E2E392-A111-48E0-AB0C-E17705A05F85}"
_FUNCTIONAL = "{99ED0160-17FF-4C44-9D98-1D7A6F941921}"   # a storage (SD, internal)
_VT_DATE, _VT_FILETIME = 7, 64
_OLE_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)


_api = None


def _lib():
    global _api
    if sys.platform != "win32":
        raise DeviceUnavailable("Phone import works on Windows only. An SD "
                                "card or camera that shows up as a drive can "
                                "be imported as a folder on any system.")
    if _api is None:
        try:
            import comtypes
            import comtypes.client as cc
        except ImportError as e:
            raise DeviceUnavailable("comtypes is not installed: run "
                                    "PhotoLibrary.bat --reinstall") from e
        comtypes.CoInitialize()
        api = cc.GetModule("portabledeviceapi.dll")
        cc.GetModule("portabledevicetypes.dll")
        import comtypes.gen.PortableDeviceTypesLib as types
        _api = (cc, api, types)
    else:
        import comtypes
        comtypes.CoInitialize()          # per thread; the server is threaded
    return _api


def _key(api, pid: int, fmtid: str = _OBJECT_FMTID):
    from comtypes import GUID
    k = api._tagpropertykey()
    k.fmtid = GUID(fmtid)
    k.pid = pid
    return k


def _manager():
    cc, api, _types = _lib()
    return api, cc.CreateObject(api.PortableDeviceManager,
                                interface=api.IPortableDeviceManager)


def _device_ids(api, mgr) -> list[str]:
    n = ctypes.c_ulong(0)
    mgr.GetDevices(ctypes.POINTER(ctypes.c_wchar_p)(), ctypes.pointer(n))
    if not n.value:
        return []
    arr = (ctypes.c_wchar_p * n.value)()
    mgr.GetDevices(ctypes.cast(arr, ctypes.POINTER(ctypes.c_wchar_p)),
                   ctypes.pointer(n))
    return [arr[i] for i in range(n.value)]


def _friendly(mgr, dev_id: str) -> str:
    n = ctypes.c_ulong(0)
    try:
        mgr.GetDeviceFriendlyName(dev_id, ctypes.POINTER(ctypes.c_ushort)(),
                                  ctypes.pointer(n))
        buf = ctypes.create_unicode_buffer(max(n.value, 1))
        mgr.GetDeviceFriendlyName(dev_id, ctypes.cast(
            buf, ctypes.POINTER(ctypes.c_ushort)), ctypes.pointer(n))
        return buf.value or dev_id
    except Exception:
        return dev_id


def list_devices() -> list[dict]:
    """Connected portable devices: [{"id", "name"}]."""
    api, mgr = _manager()
    try:
        mgr.RefreshDeviceList()
    except Exception:
        pass
    return [{"id": d, "name": _friendly(mgr, d)} for d in _device_ids(api, mgr)]


class _Session:
    """An open device: content, properties and resources."""

    def __init__(self, device_id: str, name: str):
        cc, api, types = _lib()
        self.api = api
        self.name = name
        try:
            self.dev = cc.CreateObject(api.PortableDevice,
                                       interface=api.IPortableDevice)
            info = cc.CreateObject(types.PortableDeviceValues,
                                   interface=api.IPortableDeviceValues)
            self.dev.Open(device_id, info)
            self.content = self.dev.Content()
            self.props = self.content.Properties()
        except Exception as e:
            raise DeviceUnavailable.for_device(name, str(e)) from e
        keys = cc.CreateObject(types.PortableDeviceKeyCollection,
                               interface=api.IPortableDeviceKeyCollection)
        for pid in _PIDS.values():
            keys.Add(_key(api, pid))
        self.keys = keys

    def children(self, parent: str) -> list[str]:
        enum = self.content.EnumObjects(0, parent, None)
        out = []
        while True:
            arr = (ctypes.c_wchar_p * WALK_BATCH)()
            got = ctypes.c_ulong(0)
            hr = enum._IEnumPortableDeviceObjectIDs__com_Next(
                WALK_BATCH, ctypes.cast(arr, ctypes.POINTER(ctypes.c_wchar_p)),
                ctypes.byref(got))
            out.extend(arr[i] for i in range(got.value))
            if hr != 0 or got.value == 0:       # S_FALSE: no more
                return out

    def info(self, obj: str) -> dict:
        vals = self.props.GetValues(obj, self.keys)
        api = self.api

        def s(pid):
            try:
                return vals.GetStringValue(_key(api, pid))
            except Exception:
                return None

        def guid(pid):
            try:
                return str(vals.GetGuidValue(_key(api, pid))).upper()
            except Exception:
                return None

        def size():
            try:
                return int(vals.GetUnsignedLargeIntegerValue(
                    _key(api, _PIDS["size"])))
            except Exception:
                return None

        def date(pid):
            try:
                pv = vals.GetValue(_key(api, pid))
            except Exception:
                return None
            raw = bytes(ctypes.string_at(ctypes.addressof(pv), ctypes.sizeof(pv)))
            body = raw[8:16]
            try:
                if pv.vt == _VT_DATE:
                    days = ctypes.c_double.from_buffer_copy(body).value
                    return (_OLE_EPOCH + timedelta(days=days)).timestamp()
                if pv.vt == _VT_FILETIME:
                    ft = int.from_bytes(body, "little")
                    return ft / 1e7 - 11644473600
            except (OverflowError, ValueError):
                return None
            return None

        return {"name": s(_PIDS["original_name"]) or s(_PIDS["name"]) or obj,
                "persistent_id": s(_PIDS["persistent_id"]) or obj,
                "content_type": guid(_PIDS["content_type"]),
                "size": size(),
                "mtime": date(_PIDS["modified"]) or date(_PIDS["created"]) or 0.0}

    def is_container(self, inf: dict) -> bool:
        return inf["content_type"] in (_FOLDER, _FUNCTIONAL) or inf["size"] is None

    def resolve(self, path: str) -> str:
        """Object id of a folder given as 'Internal Storage/DCIM'."""
        obj = DEVICE_OBJECT_ID
        for part in [p for p in path.replace("\\", "/").split("/") if p]:
            for child in self.children(obj):
                inf = self.info(child)
                if self.is_container(inf) and inf["name"].lower() == part.lower():
                    obj = child
                    break
            else:
                raise DeviceUnavailable(
                    f"{self.name} has no folder '{part}' in '{path}'")
        return obj


def list_folders(device_id: str, path: str = "", name: str = "") -> list[str]:
    """Folder names directly inside `path` on the device ('' = its storages)."""
    sess = _Session(device_id, name or device_id)
    parent = sess.resolve(path)
    out = []
    for child in sess.children(parent):
        inf = sess.info(child)
        if sess.is_container(inf):
            out.append(inf["name"])
    return sorted(out, key=str.lower)


class _Reader:
    """A file-like read() over a WPD IStream."""

    def __init__(self, stream):
        self.stream = stream
        # What the stream itself says it will deliver.  The importer rejects a
        # transfer that ends short of this; a phone converting on the fly can
        # differ from the size it listed, and the stream is the one sending.
        self.expected_size = None
        try:
            st = stream.Stat(1)                 # STATFLAG_NONAME
            if isinstance(st, (tuple, list)):
                st = st[0]
            size = int(st.cbSize)
            self.expected_size = size or None
        except Exception:
            pass

    def read(self, n: int = -1) -> bytes:
        n = READ_CHUNK if n is None or n < 0 else n
        buf = (ctypes.c_ubyte * n)()
        got = ctypes.c_ulong(0)
        self.stream._ISequentialStream__com_RemoteRead(buf, n, ctypes.byref(got))
        return bytes(buf[:got.value])

    def close(self):
        self.stream = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class WpdDevice:
    """A folder on a portable device, as the importer sees it."""

    def __init__(self, device_id: str, device_path: str, name: str):
        self.device_id = device_id
        self.device_path = device_path
        self.name = name
        self._sess = None

    def _session(self) -> _Session:
        if self._sess is None:
            self._sess = _Session(self.device_id, self.name)
        return self._sess

    def walk(self):
        sess = self._session()
        stack = [(sess.resolve(self.device_path), "")]
        while stack:
            obj, rel = stack.pop()
            for child in sess.children(obj):
                inf = sess.info(child)
                child_rel = f"{rel}/{inf['name']}" if rel else inf["name"]
                if sess.is_container(inf):
                    stack.append((child, child_rel))
                else:
                    yield DeviceFile(child, inf["persistent_id"], child_rel,
                                     inf["size"], inf["mtime"])

    def open(self, f: DeviceFile):
        sess = self._session()
        try:
            res = sess.content.Transfer()
            n = ctypes.c_ulong(0)
            stream = res.GetStream(f.object_id, _key(sess.api, 0, _RESOURCE_FMTID),
                                   STGM_READ, ctypes.pointer(n))
            if isinstance(stream, (tuple, list)):   # (optimal size, stream)
                stream = stream[-1]
        except Exception as e:
            raise DeviceUnavailable.for_device(self.name, str(e)) from e
        return _Reader(stream)
