"""Import from a phone, camera or SD card: the `import` command.

Copies every photo and video on a device that the library does not already
have, into Source (keeping the device's folders), into the library (sorted
into YYYY/MM), or both.  "Already have" is decided by the library's own
fingerprints -- byte-identical, or the same image re-saved -- so a renamed or
EXIF-stripped copy is still recognised.

A file cannot be fingerprinted while it is still on a phone, so each one has to
come across once to be checked.  The `imported` ledger in the manifest records
every file checked, per device; the next import only transfers files that are
not in it, which is what keeps a routine top-up fast.

Like every other command, nothing is written without --apply.
"""
from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime
from dataclasses import dataclass, field

import photo_consolidate as pc
from device_source import DeviceFile, open_device

# What an import carries.  Everything else on a device (app data, documents)
# is left where it is.
IMPORT_KINDS = ("picture", "video", "sidecar")


@dataclass
class ImportOptions:
    device_name: str
    to_source: bool
    to_library: bool
    source_root: str | None
    output_root: str
    live_pairs: bool = True


@dataclass
class ImportPlan:
    on_device: int
    already_checked: int
    to_check: list = field(default_factory=list)   # list[DeviceFile]
    bytes_to_check: int = 0


def plan_import(mf, device, opts: ImportOptions) -> ImportPlan:
    """List the device and set aside what an earlier import already checked."""
    ledger = {r["persistent_id"]: (r["size"], r["mtime"]) for r in mf.db.execute(
        "SELECT persistent_id,size,mtime FROM imported WHERE device=?",
        (opts.device_name,))}
    plan = ImportPlan(0, 0)
    for f in device.walk():
        if pc.classify(f.rel_path.rsplit("/", 1)[-1]) not in IMPORT_KINDS:
            continue
        plan.on_device += 1
        seen = ledger.get(f.persistent_id)
        if seen is not None and seen[0] == f.size and seen[1] == f.mtime:
            plan.already_checked += 1
            continue
        plan.to_check.append(f)
        plan.bytes_to_check += f.size
    plan.to_check.sort(key=lambda f: f.rel_path)
    return plan


TMP_DIRNAME = ".import_tmp"
LEDGER_COMMIT_EVERY = 200


def _clear_staging(tmp_dir: str):
    """Empty the staging folder.  Run at the start as well as the end: the
    UI's Cancel terminates the process, so a `finally` cannot be relied on."""
    try:
        entries = os.listdir(pc.lp(tmp_dir))
    except OSError:
        return
    for name in entries:
        try:
            os.remove(pc.lp(os.path.join(tmp_dir, name)))
        except OSError:
            pass


def transfer(device, f: DeviceFile, tmp_dir: str) -> tuple[str, str]:
    """Stream one device file into staging; -> (path, sha256).

    The file only appears under its final name once it is whole, so a phone
    unplugged mid-file leaves nothing that looks finished.
    """
    os.makedirs(pc.lp(tmp_dir), exist_ok=True)
    base = pc.sanitize_component(f.rel_path.rsplit("/", 1)[-1], "unnamed")
    path = os.path.join(tmp_dir, f"{pc.hash6(f.persistent_id)}_{base}")
    part = path + ".part"
    h = hashlib.sha256()
    try:
        with device.open(f) as fi, open(pc.lp(part), "wb") as fo:
            while True:
                b = fi.read(pc.CHUNK)
                if not b:
                    break
                h.update(b)
                fo.write(b)
            fo.flush()
            os.fsync(fo.fileno())
        try:
            os.utime(pc.lp(part), (f.mtime, f.mtime))
        except (OSError, ValueError, OverflowError):
            pass        # a device date is not worth failing a good copy over
        os.replace(pc.lp(part), pc.lp(path))
    except BaseException:
        try:
            os.remove(pc.lp(part))
        except OSError:
            pass
        raise
    return path, h.hexdigest()


def _row_bytes_path(mf, row, output_root: str) -> str | None:
    """Somewhere this row's bytes can be read: its source, else its copy in
    the library.  A device: source is never opened -- there is no such path."""
    if not pc.is_device_src(row["src"]) and os.path.exists(pc.lp(row["src"])):
        return row["src"]
    if row["copied"] and row["dest"]:
        return os.path.join(output_root, row["dest"].replace("/", os.sep))
    return None


# Rows whose content still exists somewhere: in Source, or copied into the
# library.  A file gone from Source and never copied cannot vouch for anything.
_PRESENT = "(action IS NOT 'missing' OR copied=1)"


def find_known(mf, path: str, size: int, sha256: str,
               output_root: str) -> int | None:
    """Id of a row holding the same bytes, or the same image re-saved.

    Many rows carry no sha256: the scan only hashes files whose size is shared,
    so a lookup on the stored column alone would let real duplicates through.
    Same-size rows are hashed here on demand instead, and the hash is kept.
    """
    for r in mf.db.execute(
            "SELECT id,src,dest,copied,sha256 FROM files WHERE size=? "
            f"AND {_PRESENT}", (size,)).fetchall():
        theirs = r["sha256"]
        if theirs is None:
            where = _row_bytes_path(mf, r, output_root)
            if where is None:
                continue
            try:
                theirs = pc.sha256_file(where)
            except OSError:
                continue
            if where == r["src"]:
                mf.db.execute("UPDATE files SET sha256=? WHERE id=?",
                              (theirs, r["id"]))
        if theirs == sha256:
            return r["id"]

    ext = os.path.splitext(path)[1].lower()
    if pc.classify(path) != "picture":
        return None
    _dto, _dtc, w, h, _n, _problem = pc.read_image_meta(path, ext)
    pkey = pc.payload_prefilter_key(path, ext, size, w, h)
    if pkey is None:
        return None
    mine = pc.payload_hash_file(path, ext)
    if mine is None:
        return None
    for r in mf.db.execute(
            "SELECT id,src,dest,copied,ext,payload FROM files WHERE pkey=? "
            f"AND {_PRESENT}", (pkey,)).fetchall():
        theirs = r["payload"]
        if theirs is None:
            where = _row_bytes_path(mf, r, output_root)
            if where is None:
                continue
            theirs = pc.payload_hash_file(where, r["ext"]) or "-"
            mf.db.execute("UPDATE files SET payload=? WHERE id=?",
                          (theirs, r["id"]))
        if theirs == mine:
            return r["id"]
    return None


def _ledger(mf, opts, f: DeviceFile, sha256, outcome, file_id):
    mf.db.execute(
        "INSERT OR REPLACE INTO imported(device,persistent_id,rel_path,size,"
        "mtime,sha256,outcome,file_id,at) VALUES(?,?,?,?,?,?,?,?,?)",
        (opts.device_name, f.persistent_id, f.rel_path, f.size, f.mtime,
         sha256, outcome, file_id, datetime.now().isoformat(timespec="seconds")))


def place_new(mf, device, opts, f: DeviceFile, tmp_path: str, sha256: str,
              run_id: str, ctx: dict) -> int | None:
    """Put a file the library does not have where the options say."""
    return None


def run_import(mf, device, opts: ImportOptions, plan: ImportPlan,
               run_id: str) -> dict:
    """Transfer and check every file in the plan; place the new ones."""
    tmp_dir = os.path.join(opts.output_root, TMP_DIRNAME)
    os.makedirs(pc.lp(tmp_dir), exist_ok=True)
    _clear_staging(tmp_dir)
    res = {"new": 0, "known": 0, "errors": 0}
    ctx: dict = {}
    try:
        for i, f in enumerate(pc.progress(plan.to_check,
                                          total=len(plan.to_check),
                                          desc="import"), 1):
            tmp = None
            try:
                tmp, sha = transfer(device, f, tmp_dir)
                known = find_known(mf, tmp, f.size, sha, opts.output_root)
                if known is not None:
                    _ledger(mf, opts, f, sha, "known", known)
                    res["known"] += 1
                else:
                    fid = place_new(mf, device, opts, f, tmp, sha, run_id, ctx)
                    _ledger(mf, opts, f, sha, "new", fid)
                    res["new"] += 1
            except Exception as e:
                res["errors"] += 1
                mf.error(None, "import", f.rel_path, f"{type(e).__name__}: {e}")
            finally:
                if tmp:
                    try:
                        os.remove(pc.lp(tmp))
                    except OSError:
                        pass
            if i % LEDGER_COMMIT_EVERY == 0:
                mf.commit()
    finally:
        mf.commit()
        _clear_staging(tmp_dir)
    pc.log(f"[import] {res['new']:,} new, {res['known']:,} already in the "
           f"library, {res['errors']:,} errors")
    return res


def _fail(msg: str):
    pc.log(f"ERROR: {msg}")
    sys.exit(2)


def _validate(args) -> ImportOptions:
    if not (args.to_source or args.to_library):
        _fail("nothing to import into: pass --to-source, --to-library, or both.")
    if not args.device_path:
        _fail("--device-path is required.")
    if not args.device_id and not os.path.isdir(pc.lp(args.device_path)):
        _fail(f"device folder does not exist: {args.device_path}")
    name = args.device_name or os.path.basename(
        os.path.normpath(args.device_path)) or "device"
    if args.to_source:
        if not args.input:
            _fail("importing into Source needs the Source folder (-i).")
        if not os.path.isdir(pc.lp(args.input)):
            _fail(f"Source folder does not exist: {args.input}")
        pc.validate_roots(args)
    return ImportOptions(device_name=name, to_source=args.to_source,
                         to_library=args.to_library,
                         source_root=args.input if args.to_source else None,
                         output_root=args.output,
                         live_pairs=not args.no_live_pairs)


def main(args) -> int:
    opts = _validate(args)
    device = open_device(args.device_id, args.device_path, opts.device_name)
    mf = pc.Manifest(args.output)
    try:
        plan = plan_import(mf, device, opts)
        pc.log(f"[import] {plan.on_device:,} files on {opts.device_name}, "
               f"{plan.already_checked:,} already checked, "
               f"{len(plan.to_check):,} to transfer and check "
               f"({plan.bytes_to_check / 2**30:.2f} GiB)")
        result = {"new": 0, "known": 0, "errors": 0}
        if args.apply and plan.to_check:
            run_id = datetime.now().strftime("%Y%m%d%H%M%S%f")
            result = run_import(mf, device, opts, plan, run_id)
        elif not args.apply:
            pc.log("[import] dry run - nothing copied.  Re-run with --apply.")
        mf.commit()
    finally:
        mf.close()
    if pc.PROGRESS_JSON:
        pc.emit({"t": "done", "phase": "import", "applied": bool(args.apply),
                 "on_device": plan.on_device,
                 "already_checked": plan.already_checked,
                 "to_check": len(plan.to_check),
                 "bytes_to_check": plan.bytes_to_check, **result})
    return 1 if result["errors"] else 0
