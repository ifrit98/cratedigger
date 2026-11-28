"""Copy a reviewed plan to its destination, byte for byte, and prove it.

    python copier.py --config cratedigger.json --out OUTPUT --plan RUN
    python copier.py ... --execute

Without --execute it checks everything and says what it would copy, and
writes nothing anywhere. With --execute, in this order:

1. The run folder must match its SHA256SUMS.txt, be marked executable, and
   be intact in at least one record folder on a drive other than the
   destination. Every input it was made from (catalogue, census, probe,
   checksums, decisions) must be unchanged, the layout and the roles of the
   drives it names too. Registering another drive afterwards is fine.
2. The restore record is written to `.cratedigger/records/<run>/` on the
   destination and read back, before any music. From then on it is intact
   on two drives at least.
3. Each row of copies.csv, one source drive at a time, in path order: the
   source is read once, hashed as it is written to `<dest>.cdpart`, flushed
   and synced; the temporary file is read back and hashed again; both must
   equal the plan's SHA-256. Only then is it given its name, and the
   source's modification time is copied where the filesystem allows. A
   file already at the destination is left alone: matching, it counts as
   copied; different, the row is refused. Nothing is ever overwritten.
   The one exception is a repair plan's damaged file (`replaces_sha256`):
   once its healthy copy is written and proven, and only if the file there
   still has exactly the bytes verify found, it is moved, never deleted,
   to `.cratedigger/quarantine/<run>/` on the same volume and logged in
   `.cratedigger/quarantine/<run>.csv`; then the copy takes its place.
4. Each file written gets a row in `.cratedigger/ledger.csv` on the
   destination, dated when it was written: path, size, SHA-256, the audio checksum (with whether it is
   exact, and the ffmpeg that made it), the run, the source and the time.
   The ledger is append-only; a reader takes the last row for a path.

One copy to a destination runs at a time: a second is refused while the
first holds its lock (in the output folder). A source drive is only ever
opened for reading. A run that stops (a crash,
a pulled cable) leaves `.cdpart` files and no partial file under a real
name. The next run removes the `.cdpart` files named by its plan, which are
the only files it deletes, skips what is done, and carries on.

Every write goes through guard.py: only primary, essentials and card
volumes, never inside `.cratedigger/` for music, never outside it for
cratedigger's own files.
"""
import argparse
import csv
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import guard  # noqa: E402
import plan  # noqa: E402
import volumes  # noqa: E402

LEDGER = "ledger.csv"
LEDGER_COLS = ["path", "size", "sha256", "audio_md5", "audio_md5_exact",
               "ffmpeg", "run", "source_volume_id", "source_path",
               "copied_at", "copied_ts"]
CHUNK = 1 << 20
# tests only: "record", "mid:N", "placed:N" or "quarantined:N" stop
# the run there;
# "readflip:N" and "writeflip:N" spoil the source's bytes as read, or the
# temporary file as written, for the file after N copied in this run
CRASH_ENV = "CRATEDIGGER_TEST_COPY_CRASH"


def crash_point():
    v = os.environ.get(CRASH_ENV) or ""
    if v == "record":
        return ("record", 0)
    if ":" in v:
        kind, n = v.split(":", 1)
        return (kind, int(n))
    return (None, 0)


def ledger_path(mount):
    return os.path.join(mount, guard.OWN_DIR, LEDGER)


def read_ledger(path):
    """{path: the last row for it}. Missing ledger: {}."""
    lp = volumes.long_path(path)
    if not os.path.exists(lp):
        return {}
    last = {}
    with open(lp, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if row.get("path"):
                last[row["path"]] = row
    return last


QUARANTINE_COLS = ["path", "sha256", "moved_to", "replaced_by_sha256",
                   "source_volume_id", "source_path", "run", "moved_at"]


def ledger_append(path, row, vols, cache=None, cols=None):
    """Append one row, creating the file with its header if needed."""
    guard.writable(path, vols, own=True, cache=cache)
    guard.makedirs(os.path.dirname(path), vols, own=True, cache=cache)
    lp = volumes.long_path(path)
    new = not os.path.exists(lp) or os.path.getsize(lp) == 0
    with open(lp, "a", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols or LEDGER_COLS,
                           extrasaction="ignore", lineterminator="\r\n")
        if new:
            fh.write("﻿")
            w.writeheader()
        w.writerow(row)
        fh.flush()
        os.fsync(fh.fileno())


def sha256_path(path):
    h = hashlib.sha256()
    with open(volumes.long_path(path), "rb") as fh:
        while True:
            b = fh.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def stale_inputs(meta):
    """Inputs that are gone or changed since the plan was made."""
    found = []

    def walk(key, node):
        if not isinstance(node, dict):
            return
        if "path" in node and "sha256" in node:
            if key == "config":
                return            # checked by what matters in it instead
            p = node["path"]
            if not os.path.exists(p):
                found.append("%s is gone" % p)
            elif plan.sha256_file(p) != node["sha256"]:
                found.append("%s has changed" % p)
            return
        for k, v in node.items():
            walk(k, v)

    walk("", meta.get("inputs") or {})
    return found


def config_problems(meta, cfg, vols):
    dest_id = meta["destination"]["volume_id"]
    out = []
    if not any(v.get("id") == dest_id and v.get("role") in guard.COPY_ROLES
               for v in vols):
        out.append("the destination %s is no longer registered as a copy "
                   "volume" % dest_id)
    if meta.get("kind") == "repair":
        for vid in meta.get("sources") or []:
            if vid == dest_id or not any(v.get("id") == vid for v in vols):
                out.append("repair source %s is not a registered drive "
                           "other than the destination" % vid)
        return out
    layout = cfg.get("layout") or plan.DEFAULT_LAYOUT
    if layout != meta.get("layout"):
        out.append("the layout in cratedigger.json changed since the plan "
                   "was made (%r, was %r)" % (layout, meta.get("layout")))
    for vid in meta.get("sources") or []:
        if not any(v.get("id") == vid and v.get("role") == "source"
                   for v in vols):
            out.append("%s is no longer registered as a source" % vid)
    return out


def record_copies(meta, folder, dest_id):
    """(good, bad): record copies on drives other than the destination."""
    with open(os.path.join(folder, plan.SUMS), "rb") as fh:
        mine = fh.read()
    here = os.path.normcase(os.path.realpath(folder))
    good, bad = [], []
    for r in meta.get("records") or []:
        p = os.path.join(r["path"], meta["run_id"])
        if os.path.normcase(os.path.realpath(p)) == here:
            continue
        now = volumes.identify(guard.existing_ancestor(p)).get("volume_id")
        if r.get("volume_id") == dest_id or now == dest_id:
            continue
        probs = plan.verify_run(p) if os.path.isdir(p) else ["missing"]
        if not probs:
            with open(os.path.join(p, plan.SUMS), "rb") as fh:
                if fh.read() != mine:
                    probs = ["differs from the working copy"]
        (bad if probs else good).append((p, now or r.get("volume_id"),
                                         probs))
    return good, bad


def run_sheets(folder):
    """[(name, bytes)] of a run folder, as listed in its checksums."""
    with open(os.path.join(folder, plan.SUMS), encoding="ascii") as fh:
        names = [ln.split("  ", 1)[1].strip() for ln in fh if "  " in ln]
    sheets = []
    for n in names + [plan.SUMS]:
        with open(os.path.join(folder, n), "rb") as fh:
            sheets.append((n, fh.read()))
    return sheets


def hold_lock(out, dest_id):
    """One copy to a destination at a time, from this output folder.

    An OS lock on a file in the output folder, held until the process ends;
    a run that dies releases it, so it never needs removing.
    """
    folder = os.path.join(out, "locks")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "copy-%s.lock" % dest_id)
    fh = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        sys.exit("refusing: another copy to %s is running (it holds %s)"
                 % (dest_id, path))
    return fh


def put_record(folder, meta, mount, vols):
    """The restore record on the destination, written once, read back."""
    target = os.path.join(mount, guard.OWN_DIR, "records", meta["run_id"])
    guard.writable(os.path.join(target, plan.SUMS), vols, own=True)
    with open(os.path.join(folder, plan.SUMS), "rb") as fh:
        mine = fh.read()
    if os.path.isdir(target):
        probs = plan.verify_run(target)
        if not probs:
            with open(os.path.join(target, plan.SUMS), "rb") as fh:
                if fh.read() != mine:
                    probs = ["differs from the working copy"]
        return target, probs, False
    guard.makedirs(os.path.dirname(target), vols, own=True)
    partial = target + ".partial"
    if os.path.isdir(partial):
        return target, ["%s is left from an interrupted run; check it and "
                        "move it aside" % partial], False
    plan.write_run(target, run_sheets(folder))
    return target, plan.verify_run(target), True


def audio_fields(meta):
    """{(volume_id, path): hashes row} from the checksums the plan used."""
    got = {}
    for vid, ins in ((meta.get("inputs") or {}).get("volumes") or {}).items():
        h = (ins or {}).get("hashes") or {}
        for r in plan.read_jsonl(h.get("path") or ""):
            got[(vid, r.get("path"))] = r
    return got


class Copier:
    def __init__(self, meta, rows, mount, vols, ledger, audio, log):
        self.meta, self.rows, self.mount, self.vols = meta, rows, mount, vols
        self.ledger, self.audio, self.log = ledger, audio, log
        self.lpath = ledger_path(mount)
        self.copied = 0
        self.crash = crash_point()
        self.counts = {"copied": 0, "already there": 0, "refused": 0,
                       "error": 0, "not connected": 0, "replaced": 0}
        self.seen = {}            # guard.writable's cache, per folder

    def final(self, row):
        return os.path.join(self.mount, *row["dest_path"].split("/"))

    def note(self, row, result, detail=""):
        self.counts[result] += 1
        self.log.write(json.dumps({
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "dest_path": row["dest_path"],
            "source_volume_id": row["source_volume_id"],
            "source_path": row["source_path"], "result": result,
            "detail": detail}, ensure_ascii=False) + "\n")
        self.log.flush()
        if result in ("refused", "error"):
            print("  %s %s: %s" % (result, row["dest_path"], detail))

    def add_ledger(self, row, fresh=False):
        """A ledger row for a file now at its destination. A file this run
        wrote (`fresh`) always gets one dated now, so any verify from before
        it, of this volume or its backup, no longer counts for it. A repair
        puts back the bytes the ledger already has, so the row keeps the
        drive they first came from: the next repair may need it."""
        have = self.ledger.get(row["dest_path"])
        same = have if have and have.get("sha256") == row["sha256"] else None
        if same and not fresh:
            return
        a = self.audio.get((row["source_volume_id"], row["source_path"])) \
            or same or {}
        entry = {"path": row["dest_path"], "size": row["size"],
                 "sha256": row["sha256"],
                 "audio_md5": a.get("audio_md5") or "",
                 "audio_md5_exact": {True: "yes", False: "no"}.get(
                     a.get("audio_md5_exact"), a.get("audio_md5_exact", "")),
                 "ffmpeg": a.get("ffmpeg") or "",
                 "run": self.meta["run_id"],
                 "source_volume_id": (same or row)["source_volume_id"],
                 "source_path": (same or row)["source_path"],
                 "copied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "copied_ts": "%.3f" % time.time()}
        ledger_append(self.lpath, entry, self.vols, cache=self.seen)
        self.ledger[row["dest_path"]] = entry

    def one(self, row, src_root):
        final = self.final(row)
        want, size = row["sha256"], int(row["size"] or 0)
        try:
            guard.writable(final, self.vols, cache=self.seen)
        except guard.Refused as e:
            return self.note(row, "refused", str(e))
        lf = volumes.long_path(final)
        replaces = row.get("replaces_sha256") or ""
        replacing = False
        if os.path.lexists(lf):
            regular = os.path.isfile(lf) and not os.path.islink(lf)
            got = sha256_path(final) if regular else None
            if got == want:
                self.add_ledger(row)
                return self.note(row, "already there")
            if not (replaces and got == replaces):
                return self.note(row, "refused", "a different file is "
                                 "already there%s; nothing is overwritten"
                                 % (" (it changed since verify)"
                                    if replaces else ""))
            replacing = True
        src = os.path.join(src_root, *row["source_path"].split("/"))
        try:
            st = os.stat(volumes.long_path(src))
        except OSError as e:
            return self.note(row, "error", "source unreadable: %s"
                             % (e.strerror or e))
        if st.st_size != size:
            return self.note(row, "error", "the source is %d bytes, the "
                             "plan says %d: it changed since it was hashed"
                             % (st.st_size, size))
        guard.makedirs(os.path.dirname(final), self.vols, cache=self.seen)
        tmp = final + guard.TEMP_SUFFIX
        guard.remove_own_temp(tmp, self.vols, cache=self.seen)
        h, n = hashlib.sha256(), 0
        dying = self.crash == ("mid", self.copied)
        misread = self.crash == ("readflip", self.copied)
        try:
            with open(volumes.long_path(src), "rb") as fi, \
                    guard.new_temp(final) as fo:
                while True:
                    b = fi.read(CHUNK)
                    if not b:
                        break
                    if dying:
                        fo.write(b[:max(1, len(b) // 2)])
                        fo.flush()
                        os._exit(9)
                    if misread:
                        b, misread = bytes([b[0] ^ 0xFF]) + b[1:], False
                    h.update(b)
                    fo.write(b)
                    n += len(b)
                fo.flush()
                os.fsync(fo.fileno())
        except OSError as e:
            guard.remove_own_temp(tmp, self.vols, cache=self.seen)
            return self.note(row, "error", "copy failed: %s"
                             % (e.strerror or e))
        if n != size or h.hexdigest() != want:
            guard.remove_own_temp(tmp, self.vols, cache=self.seen)
            return self.note(row, "error", "the source does not match the "
                             "plan's checksum: it changed since it was "
                             "hashed")
        if self.crash == ("writeflip", self.copied):
            with open(volumes.long_path(tmp), "r+b") as fh:
                first = fh.read(1)
                fh.seek(0)
                fh.write(bytes([first[0] ^ 0xFF]))
        if sha256_path(tmp) != want:
            guard.remove_own_temp(tmp, self.vols, cache=self.seen)
            return self.note(row, "error", "the copy read back differently "
                             "from what was written: check the destination")
        if replacing:
            # the healthy copy is written and proven; only now, and only if
            # the file there still has the bytes verify found, move it aside
            if sha256_path(final) != replaces:
                guard.remove_own_temp(tmp, self.vols, cache=self.seen)
                return self.note(row, "refused", "the file there changed "
                                 "during the copy; nothing was moved")
            try:
                moved = guard.quarantine(final, self.meta["run_id"],
                                         self.vols, cache=self.seen)
            except (guard.Refused, OSError) as e:
                guard.remove_own_temp(tmp, self.vols, cache=self.seen)
                return self.note(row, "refused", "could not move the "
                                 "damaged file aside: %s" % e)
            ledger_append(os.path.join(self.mount, guard.OWN_DIR,
                                       "quarantine",
                                       self.meta["run_id"] + ".csv"),
                          {"path": row["dest_path"], "sha256": replaces,
                           "moved_to": volumes.relative_to(moved,
                                                           self.mount),
                           "replaced_by_sha256": want,
                           "source_volume_id": row["source_volume_id"],
                           "source_path": row["source_path"],
                           "run": self.meta["run_id"],
                           "moved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
                          self.vols, cache=self.seen, cols=QUARANTINE_COLS)
            if self.crash == ("quarantined", self.copied):
                os._exit(9)
        try:
            guard.place(tmp, final)
        except FileExistsError:
            guard.remove_own_temp(tmp, self.vols, cache=self.seen)
            return self.note(row, "refused", "a file appeared there during "
                             "the copy; nothing is overwritten")
        try:
            os.utime(lf, ns=(st.st_atime_ns, st.st_mtime_ns))
        except OSError:
            pass                  # some shares keep their own times
        self.copied += 1
        if self.crash == ("placed", self.copied):
            os._exit(9)
        self.add_ledger(row, fresh=True)
        return self.note(row, "replaced" if replacing else "copied")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--plan", required=True, metavar="RUN",
                    help="a run ID in OUT/plan, or a run folder")
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    cfg_path = os.path.abspath(args.config)
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    vols = cfg.get("volumes") or []
    roles = {v["id"]: v.get("role") for v in vols}
    alias = {v["id"]: v.get("alias") or v["id"] for v in vols}
    order = {v["id"]: i for i, v in enumerate(vols)}
    hints = {}
    for v in vols:
        hints.setdefault(v["id"], []).append(v.get("last_mount"))
    out = os.path.abspath(args.out)
    plan.check_output(out, roles)

    folder = args.plan if os.path.isdir(args.plan) else \
        os.path.join(out, "plan", args.plan)
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        sys.exit("no plan %s" % folder)
    problems = plan.verify_run(folder)
    if problems:
        sys.exit("refusing: the plan does not match its %s: %s"
                 % (plan.SUMS, "; ".join(problems)))
    with open(os.path.join(folder, "plan.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    if not meta.get("executable"):
        sys.exit("refusing: the plan is not executable:\n  - "
                 + "\n  - ".join(meta.get("not_executable_because") or []))
    dest_id = meta["destination"]["volume_id"]
    refusals = stale_inputs(meta) + config_problems(meta, cfg, vols)
    if refusals:
        sys.exit("refusing: the plan is stale; plan again:\n  - "
                 + "\n  - ".join(refusals))
    good, bad = record_copies(meta, folder, dest_id)
    for p, vid, probs in bad:
        print("warning: record copy %s (%s): %s" % (p, vid,
                                                    "; ".join(probs)))
    if not good:
        sys.exit("refusing: the restore record is not intact in any record "
                 "folder on a drive other than the destination")
    dest = next(v for v in vols if v.get("id") == dest_id
                and v.get("role") in guard.COPY_ROLES)
    mount = volumes.where(dest_id, hints.get(dest_id, []))
    if not mount:
        sys.exit("refusing: the destination %s (%s) is not connected"
                 % (alias.get(dest_id), dest_id))

    with open(os.path.join(folder, "copies.csv"), encoding="utf-8-sig",
              newline="") as fh:
        rows = [r for r in csv.DictReader(fh)
                if r.get("dest_volume_id") == dest_id]
    if any(r["source_volume_id"] == dest_id for r in rows):
        sys.exit("refusing: the plan copies from the destination to itself")
    unsafe = []
    for r in rows:
        for k in ("dest_path", "source_path"):
            try:
                guard.check_rel(r.get(k))
            except guard.Refused as e:
                unsafe.append(str(e))
    if unsafe:
        sys.exit("refusing: the plan has paths that could leave their "
                 "drive; nothing was written:\n  - " + "\n  - ".join(
                     unsafe[:10]))
    rows.sort(key=lambda r: (order.get(r["source_volume_id"], 1 << 30),
                             r["source_volume_id"], r["source_path"]))
    src_root = {vid: volumes.where(vid, hints.get(vid, []))
                for vid in sorted({r["source_volume_id"] for r in rows})}
    ledger = read_ledger(ledger_path(mount))

    todo, done, need, moves = [], 0, 0, []
    for r in rows:
        final = os.path.join(mount, *r["dest_path"].split("/"))
        lf = volumes.long_path(final)
        have = ledger.get(r["dest_path"])
        if r.get("replaces_sha256"):
            # a repair: only the bytes say whether it is done
            got = sha256_path(final) if os.path.isfile(lf) else None
            if got == r["sha256"]:
                done += 1
                continue
            if got == r["replaces_sha256"]:
                moves.append(r["dest_path"])
        elif have and have.get("sha256") == r["sha256"] and \
                os.path.isfile(lf) and \
                os.path.getsize(lf) == int(r["size"] or 0):
            done += 1
            continue
        todo.append(r)
        # a file moved to quarantine stays on the volume, so its
        # replacement needs room of its own
        if not os.path.lexists(lf) or r["dest_path"] in moves:
            need += int(r["size"] or 0)
    free = plan.free_space(mount)
    fits = need * (1 + plan.SPARE) <= free
    print("plan %s -> %s (%s)" % (meta["run_id"], dest.get("alias"), mount))
    print("  %d files: %d done before, %d to do (%.2f GB, %.2f GB free)"
          % (len(rows), done, len(todo), need / 1e9, free / 1e9))
    print("  the restore record is intact in %d record folder%s on other "
          "drives" % (len(good), "" if len(good) == 1 else "s"))
    for vid, root in src_root.items():
        print("  source %s: %s" % (alias.get(vid, vid),
                                   root or "NOT CONNECTED"))
    if moves:
        print("  %d damaged file%s will be moved, not deleted, to %s/"
              "quarantine/%s/ before %s replaced:" % (
                  len(moves), "" if len(moves) == 1 else "s", guard.OWN_DIR,
                  meta["run_id"], "it is" if len(moves) == 1 else
                  "they are"))
        for m in moves[:20]:
            print("    %s" % m)
    if not args.execute:
        print("dry run: nothing written. Run again with --execute to copy.")
        return 0
    if not fits:
        sys.exit("refusing: %.2f GB to copy (with 5%% to spare) does not "
                 "fit the %.2f GB free" % (need * (1 + plan.SPARE) / 1e9,
                                           free / 1e9))

    lock = hold_lock(out, dest_id)  # noqa: F841 -- held until exit
    try:
        target, probs, wrote = put_record(folder, meta, mount, vols)
    except guard.Refused as e:
        sys.exit(str(e))
    if probs:
        sys.exit("refusing: the restore record on the destination, %s: %s"
                 % (target, "; ".join(probs)))
    print("  restore record %s %s and verified" % (
        target, "written" if wrote else "already there"))
    if crash_point() == ("record", 0):
        os._exit(9)

    # the only deletes: this plan's own temporary files, left by a crash,
    # each where the guard allows the file itself to go
    left, seen = 0, {}
    for r in rows:
        tmp = os.path.join(mount, *r["dest_path"].split("/")) + \
            guard.TEMP_SUFFIX
        if os.path.exists(volumes.long_path(tmp)):
            try:
                guard.remove_own_temp(tmp, vols, cache=seen)
            except guard.Refused as e:
                print("  left in place: %s" % e)
                continue
            left += 1
    if left:
        print("  removed %d temporary files left by an interrupted run"
              % left)

    logs = os.path.join(out, "logs")
    os.makedirs(logs, exist_ok=True)
    log_file = os.path.join(logs, "copy-%s-%s.jsonl" % (
        meta["run_id"], time.strftime("%Y%m%d-%H%M%S")))
    with open(log_file, "a", encoding="utf-8") as log:
        c = Copier(meta, rows, mount, vols, ledger, audio_fields(meta), log)
        for r in todo:
            root = src_root.get(r["source_volume_id"])
            if not root:
                c.note(r, "not connected", "connect %s and run again"
                       % alias.get(r["source_volume_id"]))
                continue
            c.one(r, root)
    n = c.counts
    moved = (" (the damaged files are in %s/quarantine/%s/)" % (
        guard.OWN_DIR, meta["run_id"])) if n["replaced"] else ""
    print("copied %d, replaced %d%s, already there %d, refused %d, errors "
          "%d, source not connected %d; %d done before" % (
              n["copied"], n["replaced"], moved, n["already there"],
              n["refused"], n["error"], n["not connected"], done))
    print("log: %s" % log_file)
    if n["refused"] or n["error"] or n["not connected"]:
        print("not finished: fix the rows above and run again; finished "
              "rows are skipped")
        return 1
    print("finished. Next: cratedigger verify --volume %s"
          % dest.get("alias"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
