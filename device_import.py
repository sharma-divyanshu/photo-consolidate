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

import os
import sys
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
            from datetime import datetime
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
