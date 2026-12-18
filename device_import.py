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
import shutil
import sys
from datetime import datetime, timedelta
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
        full = pc.lp(os.path.join(tmp_dir, name))
        try:
            if os.path.isdir(full):
                shutil.rmtree(full, ignore_errors=True)
            else:
                os.remove(full)
        except OSError:
            pass


def transfer(device, f: DeviceFile, tmp_dir: str) -> tuple[str, str]:
    """Stream one device file into staging; -> (path, sha256).

    The file only appears under its final name once it is whole, so a phone
    unplugged mid-file leaves nothing that looks finished.
    """
    # One folder per file, so the staged copy keeps its own name: a date is
    # read from the file name when there is no better one.
    base = pc.sanitize_component(f.rel_path.rsplit("/", 1)[-1], "unnamed")
    holder = os.path.join(tmp_dir, pc.hash6(f.persistent_id))
    os.makedirs(pc.lp(holder), exist_ok=True)
    path = os.path.join(holder, base)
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


def _split(rel_path: str) -> tuple[str, str]:
    d, _, name = rel_path.rpartition("/")
    return d, name


def _stem_key(rel_path: str) -> tuple[str, str]:
    d, name = _split(rel_path)
    return d.lower(), os.path.splitext(name)[0].lower()


def _clean_parts(rel_dir: str) -> list[str]:
    return [pc.sanitize_component(c) for c in rel_dir.split("/") if c]


def _free_path(path: str, sha256: str) -> tuple[str, bool]:
    """A path that will not overwrite anything; -> (path, already_there).

    A different file in the way gives this one a content-derived suffix, the
    same rule as the library uses, so a rerun reproduces the same name."""
    stem, ext = os.path.splitext(path)
    cands = [path] + [f"{stem}_{sha256[:6]}{ext}"] + [
        f"{stem}_{sha256[:6]}_{i}{ext}" for i in range(2, pc.MAX_PLACE_ATTEMPTS)]
    for c in cands:
        if not os.path.exists(pc.lp(c)):
            return c, False
        try:
            if pc.sha256_file(c) == sha256:
                return c, True
        except OSError:
            pass
    raise RuntimeError(f"no free name for {path}")


def place_in_source(tmp_path: str, f: DeviceFile, opts: ImportOptions,
                    sha256: str, stem_hint: str | None = None) -> str:
    """Copy into Source/<device>/<path on device>; -> the path written."""
    d, name = _split(f.rel_path)
    name = pc.sanitize_component(name, "unnamed")
    if stem_hint:
        name = stem_hint + os.path.splitext(name)[1]
    target = os.path.join(opts.source_root,
                          pc.sanitize_component(opts.device_name, "device"),
                          *_clean_parts(d), name)
    target, there = _free_path(target, sha256)
    if not there:
        os.makedirs(pc.lp(os.path.dirname(target)), exist_ok=True)
        got = pc.copy_and_hash(tmp_path, target)
        if got != sha256:
            os.remove(pc.lp(target))
            raise OSError(f"copy into Source did not verify: {target}")
    return target


def _taken(mf, ctx) -> dict:
    """Every library path already claimed, copied or still planned: a pending
    consolidate would otherwise copy over a file the import put there."""
    if "taken" not in ctx:
        ctx["taken"] = {r["dest"].lower(): (r["sha256"], r["src"], r["id"])
                        for r in mf.db.execute(
                            "SELECT id,src,dest,sha256 FROM files "
                            "WHERE dest IS NOT NULL")}
    return ctx["taken"]


def _device_label(mf, opts, f: DeviceFile, sha256: str) -> str:
    label = f"device:{opts.device_name}/{f.rel_path}"
    if mf.db.execute("SELECT 1 FROM files WHERE src=?", (label,)).fetchone():
        # A phone reset restarts its numbering: same path, different photo.
        label += f"#{sha256[:6]}"
    return label


def _still_ts(mf, opts, ctx, f: DeviceFile):
    """The capture time of the Live Photo still this video belongs to."""
    hit = ctx.setdefault("stills", {}).get(_stem_key(f.rel_path))
    if hit is not None:
        return hit
    d, name = _split(f.rel_path)
    prefix = (f"{d}/" if d else "") + os.path.splitext(name)[0] + "."
    for r in mf.db.execute(
            "SELECT i.rel_path, x.ts FROM imported i JOIN files x "
            "ON x.id=i.file_id WHERE i.device=? AND i.rel_path >= ? "
            "AND i.rel_path < ?", (opts.device_name, prefix, prefix + "\uffff")):
        if pc.classify(r["rel_path"]) == "picture" and r["ts"]:
            return r["ts"]
    return None


def note_known(mf, ctx, f: DeviceFile, file_id: int):
    """A picture the library already had can still anchor its Live Photo
    video and its sidecars."""
    r = mf.db.execute("SELECT ts,dest,copied FROM files WHERE id=?",
                      (file_id,)).fetchone()
    if r is None:
        return
    key = _stem_key(f.rel_path)
    if pc.classify(f.rel_path) == "picture" and r["ts"]:
        ctx.setdefault("stills", {})[key] = r["ts"]
    if r["copied"] and r["dest"]:
        ctx.setdefault("lib_parents", {}).setdefault(key, r["dest"])


def place_in_library(mf, tmp_path: str, f: DeviceFile, opts: ImportOptions,
                     sha256: str, run_id: str, ctx: dict,
                     src_path: str | None) -> int | None:
    """Date the file, file it into YYYY/MM, and record it; -> files.id."""
    d, name = _split(f.rel_path)
    name = pc.sanitize_component(name, "unnamed")
    ext = os.path.splitext(name)[1].lower()
    kind = pc.classify(name)
    taken = _taken(mf, ctx)
    key = _stem_key(f.rel_path)

    if src_path:
        st = os.stat(pc.lp(src_path))
        src, parent, size, mtime = (src_path, os.path.dirname(src_path),
                                    st.st_size, st.st_mtime)
        name = os.path.basename(src_path)
    else:
        src = _device_label(mf, opts, f, sha256)
        parent = f"device:{opts.device_name}/{d}"
        size, mtime = f.size, f.mtime

    if kind == "sidecar":
        parent_dest = ctx.get("lib_parents", {}).get(key)
        if parent_dest is None:
            pc.log(f"[import] {f.rel_path}: no picture to go with, "
                   f"left out of the library")
            return None
        base = os.path.splitext(parent_dest)[0]
        rel = base + os.path.splitext(name)[1]
        i = 1
        while rel.lower() in taken:
            i += 1
            rel = f"{base}_{sha256[:6]}" + (f"_{i}" if i > 2 else "") \
                + os.path.splitext(name)[1]
            if i > pc.MAX_PLACE_ATTEMPTS:
                raise RuntimeError(f"no free sidecar name for {f.rel_path}")
        ts = ts_source = note = None
        w = h = duration = pkey = payload = None
        exif_count = 0
        action = "sidecar"
    else:
        row = {"id": None, "src": tmp_path, "ext": ext, "kind": kind,
               "size": f.size, "mtime": f.mtime}
        (_id, ts, ts_source, note, w, h, exif_count, duration, pkey,
         err) = pc._meta_worker(row, datetime.now() + timedelta(days=1), True)
        if err:
            mf.error(None, "metadata", src, err)
        if (kind == "video" and opts.live_pairs and duration is not None
                and duration <= pc.LIVE_PHOTO_MAX_SECONDS):
            still = _still_ts(mf, opts, ctx, f)
            if still:
                ts, ts_source = still, "live_pair"
        if ts:
            rel_dir = f"{ts[0:4]}/{ts[5:7]}"
        else:
            rel_dir = "/".join(["unclassified",
                                pc.sanitize_component(opts.device_name, "device")]
                               + (_clean_parts(d) or ["_root"]))
        stem = os.path.splitext(name)[0]
        rel = pc._place(taken, rel_dir, stem, os.path.splitext(name)[1],
                        opts.output_root, mf,
                        {"id": None, "src": src, "sha256": sha256})
        payload = pc.payload_hash_file(tmp_path, ext) if kind == "picture" else None
        action = "copy"

    dst = os.path.join(opts.output_root, rel.replace("/", os.sep))
    os.makedirs(pc.lp(os.path.dirname(dst)), exist_ok=True)
    if os.path.exists(pc.lp(dst)):
        raise RuntimeError(f"library path already exists: {rel}")
    if pc.copy_and_hash(tmp_path, dst) != sha256:
        os.remove(pc.lp(dst))
        raise OSError(f"copy into the library did not verify: {rel}")
    partial = pc.partial_hash_file(tmp_path, f.size)
    cur = mf.db.execute(
        "INSERT INTO files(src,parent,name,ext,size,mtime,kind,meta_done,ts,"
        "ts_source,ts_note,width,height,exif_count,duration,partial,sha256,"
        "payload,pkey,action,dest,copied,verified,imported_run) "
        "VALUES(?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,?)",
        (src, parent, name, ext, size, mtime, kind, ts, ts_source, note, w, h,
         exif_count, duration, partial, sha256, payload, pkey, action, rel,
         run_id))
    fid = cur.lastrowid
    taken[rel.lower()] = (sha256, src, fid)
    if kind == "picture":
        ctx.setdefault("stills", {})[key] = ts
        ctx.setdefault("lib_parents", {})[key] = rel
    return fid


def place_new(mf, device, opts, f: DeviceFile, tmp_path: str, sha256: str,
              run_id: str, ctx: dict) -> int | None:
    """Put a file the library does not have where the options say."""
    src_path = None
    if opts.to_source:
        hint = None
        if pc.classify(f.rel_path) == "sidecar":
            hint = ctx.get("src_parents", {}).get(_stem_key(f.rel_path))
        src_path = place_in_source(tmp_path, f, opts, sha256, hint)
        if pc.classify(f.rel_path) == "picture":
            ctx.setdefault("src_parents", {})[_stem_key(f.rel_path)] = \
                os.path.splitext(os.path.basename(src_path))[0]
    if opts.to_library:
        return place_in_library(mf, tmp_path, f, opts, sha256, run_id, ctx,
                                src_path)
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
        # Pictures first: a Live Photo video takes its still's date, and a
        # sidecar its picture's name, so those have to be settled first.
        order = {"picture": 0, "video": 1, "sidecar": 2}
        todo = sorted(plan.to_check, key=lambda f: (
            order.get(pc.classify(f.rel_path), 3), f.rel_path))
        for i, f in enumerate(pc.progress(todo,
                                          total=len(plan.to_check),
                                          desc="import"), 1):
            tmp = None
            try:
                tmp, sha = transfer(device, f, tmp_dir)
                known = find_known(mf, tmp, f.size, sha, opts.output_root)
                if known is not None:
                    note_known(mf, ctx, f, known)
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
        if res["new"] and opts.to_library:
            mf.set("last_import", run_id)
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
