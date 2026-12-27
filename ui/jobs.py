"""Runs the CLIs as subprocesses and republishes their progress.

Every action shells out rather than importing and calling the phase functions.
That keeps one implementation of the logic: the UI cannot drift from what the
command line does, and a crash in a job cannot take the window with it.  It also
keeps torch out of this process - the classifier only loads it in its own.
"""
from __future__ import annotations

import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONSOLIDATE = os.path.join(HERE, "photo_consolidate.py")
CLASSIFY = os.path.join(HERE, "clean_library.py")

MAX_EVENTS = 2000       # ring buffer per job, so a long run cannot grow forever

# How long a cancelled job is given to stop of its own accord before it is killed
# outright.  The classifier uses it to finish the batch in hand, commit its
# decisions and write the report; a job that wants longer than this is wedged.
CANCEL_GRACE = 30.0

# Windows cannot deliver a catchable signal to another process without one:
# TerminateProcess is not a signal at all, so a job killed that way never gets
# to write anything.  A new process group is what makes CTRL_BREAK_EVENT legal.
_WINDOWS = os.name == "nt"
_GROUP_FLAG = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if _WINDOWS else 0


def _common(cfg: dict) -> list[str]:
    args = ["--workers", str(cfg.get("workers", 2))]
    if not cfg.get("verify", True):
        args.append("--no-verify")
    if cfg.get("deep_pixel"):
        args.append("--deep-pixel")
    if not cfg.get("live_pairs", True):
        args.append("--no-live-pairs")
    if not cfg.get("name_match", True):
        args.append("--no-name-match")
    if cfg.get("keep_folders"):
        args.append("--keep-folders")
    return args


def classify_plan(cfg: dict) -> dict:
    """What the last dry run left behind for `classify`, if anything.

    Read straight from the resume database rather than by running anything: the
    UI needs this to decide whether to offer "continue" before it starts a job,
    and starting a job to find out would defeat the point.
    """
    import clean_library as cl

    empty = {"exists": False, "files": 0, "counts": {}, "reusable": 0,
             "made_at": None, "excluded": 0}
    d = cfg.get("nonphoto_dir") or cfg.get("review_dir")
    if not d:
        return empty
    path = cl.state_path_for(None, cfg.get("nonphoto_dir"), cfg.get("review_dir"))
    if not os.path.exists(path):
        return empty
    key = cl.plan_key(cfg)
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            cols = {r["name"] for r in db.execute("PRAGMA table_info(seen)")}
            if "applied" not in cols:
                return empty          # written before plans existed
            held = "excluded" in cols
            rows = db.execute(
                "SELECT verdict, plan_key, "
                + ("excluded" if held else "0 AS excluded")
                + " FROM seen WHERE applied=0").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return empty                  # mid-write, or not a database we know
    if not rows:
        return empty
    # A held file is unapplied for good, so it is no part of the plan the UI
    # offers to continue -- counting it there would promise a move that will
    # never happen.
    excluded = sum(1 for r in rows if r["excluded"])
    rows = [r for r in rows if not r["excluded"]]
    if not rows:
        return dict(empty, excluded=excluded)
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {"exists": True, "files": len(rows), "counts": counts,
            "excluded": excluded,
            # A plan made under settings since edited is still a plan, but
            # continuing it will re-run the model, so say so rather than
            # promise something instant.
            "reusable": sum(1 for r in rows if r["plan_key"] == key),
            "made_at": os.path.getmtime(path)}


def build_command(action: str, cfg: dict, apply: bool,
                  rescan: bool = False, apply_only: bool = False) -> list[str]:
    """The exact argv for an action.  Also shown in the UI, so a user can
    reproduce any run on the command line."""
    py = [sys.executable]
    src, out = cfg.get("source_dir", ""), cfg.get("output_dir", "")

    if action == "scan":
        return py + [CONSOLIDATE, "scan", "-i", src, "-o", out,
                     "--progress-json"] + _common(cfg)
    if action == "consolidate":
        cmd = py + [CONSOLIDATE, "run" if not apply else "apply",
                    "-i", src, "-o", out, "--progress-json"] + _common(cfg)
        if apply:
            cmd.append("--apply")
        return cmd
    if action == "audit":
        return py + [CONSOLIDATE, "audit", "-o", out, "--progress-json"]
    if action == "near-dupes":
        return py + [CONSOLIDATE, "near-dupes", "-o", out, "--progress-json",
                     "--distance", str(cfg.get("distance", 8)),
                     "--workers", str(cfg.get("workers", 2))]
    if action == "import":
        cmd = py + [CONSOLIDATE, "import", "-o", out,
                    "--device-path", cfg.get("device_path", ""),
                    "--device-name", cfg.get("device_name", ""),
                    "--progress-json"]
        if src and cfg.get("import_to_source"):
            cmd += ["-i", src]
            if cfg.get("import_source_dir"):
                cmd += ["--source-subdir", cfg["import_source_dir"]]
        if cfg.get("device_id"):
            cmd += ["--device-id", cfg["device_id"]]
        if cfg.get("import_to_source"):
            cmd.append("--to-source")
            if not cfg.get("import_keep_folders"):
                cmd.append("--flat")
        if cfg.get("import_to_library"):
            cmd.append("--to-library")
        if not cfg.get("live_pairs", True):
            cmd.append("--no-live-pairs")
        if cfg.get("keep_folders"):
            cmd.append("--keep-folders")
        if apply:
            cmd.append("--apply")
        return cmd
    if action == "classify":
        cmd = py + [CLASSIFY, "-i", out, "--progress-json",
                    "--keep-above", str(cfg.get("keep_above", 0.60)),
                    "--move-below", str(cfg.get("move_below", 0.10)),
                    "--label-above", str(cfg.get("label_above", 0.20)),
                    "--frames", str(cfg.get("frames", 3))]
        if cfg.get("nonphoto_dir"):
            cmd += ["--nonphoto-dir", cfg["nonphoto_dir"]]
        if cfg.get("review_dir"):
            cmd += ["--review-dir", cfg["review_dir"]]
        if apply:
            cmd.append("--apply")
        if apply_only:
            cmd.append("--apply-only")
        if rescan:
            cmd.append("--rescan")
        return cmd
    raise ValueError(f"unknown action: {action}")


# Actions that write.  Anything here needs an explicit apply=True, which the UI
# only sends after the user has seen the plan.
WRITES = {"consolidate", "classify", "import"}


class Job:
    def __init__(self, action: str, cfg: dict, apply: bool, rescan: bool = False,
                 apply_only: bool = False):
        self.action = action
        self.apply = apply
        self.apply_only = apply_only
        self.cmd = build_command(action, cfg, apply, rescan, apply_only)
        self.id = f"{action}-{int(time.time() * 1000)}"
        self.started = time.time()
        self.finished = None
        self.returncode = None
        self.result = None                  # the `done` event's payload
        self.events: list[dict] = []
        self.subscribers: list[queue.Queue] = []
        self._proc = None
        self._lock = threading.Lock()
        self._cancelled = False

    # -- fan-out -----------------------------------------------------------
    def _publish(self, ev: dict):
        with self._lock:
            self.events.append(ev)
            if len(self.events) > MAX_EVENTS:
                del self.events[:len(self.events) - MAX_EVENTS]
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass

    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=512)
        with self._lock:
            for ev in self.events:          # replay so a late tab sees history
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    break
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    # -- lifecycle ---------------------------------------------------------
    def run(self):
        self._publish({"t": "start", "action": self.action, "apply": self.apply,
                       "cmd": " ".join(self.cmd)})
        # On Windows a child writes to a pipe in the locale encoding (cp1252
        # on most machines), not UTF-8, so any log line naming a file with an
        # accent in it would arrive mangled -- and the JSON events would fail to
        # parse outright.  Pin the child to UTF-8 so both ends agree.
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        try:
            # Line-buffered text pipes; stderr is folded in so a traceback or a
            # stray tqdm bar still reaches the log pane instead of vanishing.
            self._proc = subprocess.Popen(
                self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, encoding="utf-8", errors="replace",
                cwd=HERE, env=env,
                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               | _GROUP_FLAG))
        except Exception as e:
            self._publish({"t": "error", "msg": f"could not start: {e}"})
            self._finish(-1)
            return

        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    ev = json.loads(line)
                    if ev.get("t") == "done":
                        self.result = ev
                    self._publish(ev)
                    continue
                except ValueError:
                    pass
            self._publish({"t": "log", "msg": line})

        self._finish(self._proc.wait())

    def _finish(self, code: int):
        self.returncode = code
        self.finished = time.time()
        self._publish({"t": "end", "returncode": code,
                       "cancelled": self._cancelled,
                       "seconds": round(self.finished - self.started, 1),
                       "result": self.result})

    def cancel(self):
        """Ask the job to stop, and make sure it eventually does.

        Asking first matters because these jobs move files: the classifier
        answers a signal by finishing the batch in hand, committing its
        decisions and writing the report, which is what makes a cancelled run
        resumable instead of a pile of moved files with no record.  A job that
        ignores the ask for CANCEL_GRACE seconds is killed anyway.
        """
        if self._cancelled:
            return
        self._cancelled = True
        p = self._proc
        if not p or p.poll() is not None:
            return
        self._publish({"t": "log", "msg": "[cancel] asked the job to stop; "
                                          "it will finish the step in hand"})
        try:
            p.send_signal(signal.CTRL_BREAK_EVENT if _WINDOWS else signal.SIGTERM)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
            return
        threading.Thread(target=self._kill_if_stuck, args=(p,),
                         name=f"cancel-{self.id}", daemon=True).start()

    def _kill_if_stuck(self, p):
        try:
            p.wait(timeout=CANCEL_GRACE)
        except Exception:
            self._publish({"t": "log", "msg": f"[cancel] still running after "
                                              f"{CANCEL_GRACE:.0f}s; killing it"})
            try:
                p.kill()
            except Exception:
                pass

    @property
    def running(self) -> bool:
        return self.finished is None

    def status(self) -> dict:
        return {"id": self.id, "action": self.action, "apply": self.apply,
                "running": self.running, "returncode": self.returncode,
                "cancelled": self._cancelled, "result": self.result,
                "cmd": " ".join(self.cmd),
                "seconds": round((self.finished or time.time()) - self.started, 1)}


class JobManager:
    """One job at a time.

    These jobs copy gigabytes and rewrite a manifest; two of them against the
    same output would race on both.  Serialising is simpler than making them
    safe to interleave, and matches how anyone would use it anyway.
    """

    def __init__(self):
        self.current: Job | None = None
        self.history: list[Job] = []
        self._lock = threading.Lock()

    def start(self, action: str, cfg: dict, apply: bool = False,
              rescan: bool = False, apply_only: bool = False) -> Job:
        with self._lock:
            if self.current is not None and self.current.running:
                raise RuntimeError(
                    f"'{self.current.action}' is still running - wait for it to "
                    f"finish or cancel it first")
            job = Job(action, cfg, apply, rescan, apply_only)
            self.current = job
            self.history.append(job)
            del self.history[:-20]
        threading.Thread(target=job.run, name=f"job-{job.id}",
                         daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        for j in reversed(self.history):
            if j.id == job_id:
                return j
        return None
