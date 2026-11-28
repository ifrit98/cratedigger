"""Prove a copy volume, or its backup, still holds what was copied to it.

    python verify.py --config cratedigger.json --out OUTPUT --volume nas
    python verify.py ... --volume nas-usb            the backup, against the
                                                     NAS's ledger
    python verify.py ... --quick                     presence and size only
    python verify.py ... --sample 5                  re-hash 5% at random

Reads only; it writes its report to the output folder and, when files are
missing or damaged on a copy volume, a repair plan beside the copy plans.

A full run re-hashes every file in the ledger. A SHA-256 that differs is
looked at further: for audio, the decoded audio is checksummed again.

- **ok**: the SHA-256 matches the ledger.
- **tags changed**: the audio is unchanged. No tag run is logged yet (M5),
  so every one is reported.
- **damaged**: the audio differs, or no longer decodes. A lossy file whose
  decode was made by another ffmpeg is reported as **changed, can't tell**
  instead, because decoders differ in their last bits.
- **changed**: a file that isn't audio has different bytes.
- **missing**: in the ledger, not on the volume.

Files on the volume that aren't in the ledger, and `.cdpart` files left by
an interrupted copy, are listed. They count against nothing.

The report goes to `OUTPUT/verify/<volume>-<time>.json`, with each file's
result. retire-check counts a file as verified only from a run that
re-hashed it (a full run, or a sample that drew it), after it was copied.
A `--quick` run never counts.

A repair plan (`OUTPUT/plan/repair-<alias>-<time>/`, and every record
folder) names, for each file missing or damaged, a healthy copy: the backup,
or the drive it was copied from, whichever still matches the ledger's
SHA-256 when the plan is made. A damaged or changed file still in place is
listed with the SHA-256 verify found (`replaces_sha256`) and where it will
go: the copier moves it into `.cratedigger/quarantine/<run>/` on the same
volume, never deletes it, and only while it still has those bytes, then
puts the healthy copy in its place. The plan is executable when every file
in it has a healthy copy. A backup is never repaired by cratedigger; the
NAS's own backup job refreshes it from the NAS.
"""
import argparse
import csv
import json
import math
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import census  # noqa: E402
import copier  # noqa: E402
import guard  # noqa: E402
import hashes  # noqa: E402
import plan  # noqa: E402
import volumes  # noqa: E402

FORMAT = "cratedigger-verify/1"
REHASHED = ("full", "sample")
BAD = ("missing", "damaged", "changed")
REPAIR_FILE_COLS = ["volume_id", "path", "status", "detail", "sha256", "size",
                    "source_volume_id", "source_path", "candidates",
                    "replaces_sha256", "quarantine_path"]
REPAIR_COPY_COLS = plan.COPY_COLS + ["replaces_sha256"]


def check_file(full, rel, want, vid, quick):
    """{status, detail} for one ledger row."""
    lf = volumes.long_path(full)
    if not os.path.isfile(lf):
        return {"status": "missing"}
    size = os.path.getsize(lf)
    if quick:
        if str(size) == str(want.get("size")):
            return {"status": "present"}
        return {"status": "size differs",
                "detail": "%d bytes, %s in the ledger" % (size,
                                                          want.get("size"))}
    got = copier.sha256_path(full)
    if got == want.get("sha256"):
        return {"status": "ok"}
    if not want.get("audio_md5"):
        return {"status": "changed", "sha256": got}
    row = hashes.hash_file((lf, rel, "audio", vid, None))
    if row.get("error") or row.get("damaged"):
        return {"status": "damaged", "sha256": got,
                "detail": "; ".join(row.get("damage") or
                                    [row.get("error") or "does not decode"])}
    if row.get("audio_md5") == want.get("audio_md5"):
        return {"status": "tags changed", "sha256": got,
                "detail": "the audio is unchanged; no tag run is logged"}
    if want.get("audio_md5_exact") != "yes" and \
            row.get("ffmpeg") != want.get("ffmpeg"):
        return {"status": "changed, can't tell", "sha256": got,
                "detail": "a lossy file, decoded by %s, was %s"
                % (row.get("ffmpeg"), want.get("ffmpeg"))}
    return {"status": "damaged", "sha256": got,
            "detail": "the decoded audio differs"}


def extras(mount, ledger):
    """Files on the volume that the ledger doesn't hold, and leftovers."""
    found = []
    for d, subs, fs in os.walk(volumes.long_path(mount)):
        subs[:] = sorted(x for x in subs if x != guard.OWN_DIR
                         and not census.is_junk_dir(x))
        for f in sorted(fs):
            if census.is_os_junk(f):
                continue
            rel = os.path.relpath(os.path.join(d, f),
                                  volumes.long_path(mount)).replace("\\", "/")
            if rel.endswith(guard.TEMP_SUFFIX):
                found.append({"path": rel, "status": "leftover temporary "
                              "file (an interrupted copy)"})
            elif rel not in ledger:
                found.append({"path": rel, "status": "not in the ledger"})
    return found


def healthy_copy(rel, want, vol, vols, hints):
    """(volume_id, path, notes): a copy that still matches the ledger."""
    notes = []
    tried = [(b["id"], rel, b.get("alias")) for b in vols
             if b.get("role") == "backup"
             and b.get("replica_of") == vol.get("alias")]
    if want.get("source_volume_id"):
        src = next((v for v in vols if v["id"] == want["source_volume_id"]),
                   {})
        tried.append((want["source_volume_id"], want.get("source_path"),
                      src.get("alias") or want["source_volume_id"]))
    for vid, path, name in tried:
        root = volumes.where(vid, hints.get(vid, []))
        if not root or not path:
            notes.append("%s: not connected" % name)
            continue
        try:
            guard.check_rel(path)
        except guard.Refused:
            notes.append("%s: unsafe path in the ledger" % name)
            continue
        full = os.path.join(root, *path.split("/"))
        if not os.path.isfile(volumes.long_path(full)):
            notes.append("%s: not there" % name)
        elif copier.sha256_path(full) != want.get("sha256"):
            notes.append("%s: differs from the ledger" % name)
        else:
            notes.append("%s: matches" % name)
            return vid, path, notes
    return None, None, notes


def repair_plan(cfg, cfg_path, out, vol, mount, report_path, bad_rows, vols,
                hints):
    roles = {v["id"]: v.get("role") for v in vols}
    records = plan.record_folders(cfg, os.path.dirname(cfg_path), out, roles)
    stamp = "repair-%s-%s" % (vol["alias"], time.strftime("%Y%m%d-%H%M%S"))
    for n in range(100):
        run_id = stamp if n == 0 else "%s-%d" % (stamp, n)
        targets = [os.path.join(out, "plan", run_id)] + \
            [os.path.join(r["path"], run_id) for r in records]
        if not any(os.path.exists(t) or os.path.exists(t + ".partial")
                   for t in targets):
            break
    else:
        sys.exit("could not name the repair plan %s" % stamp)
    files, copies, blockers = [], [], []
    unmeasured = 0
    for rel, want, res in bad_rows:
        vid, path, notes = healthy_copy(rel, want, vol, vols, hints)
        replaces = res.get("sha256") if res["status"] != "missing" else ""
        if res["status"] != "missing" and not replaces:
            unmeasured += 1
        qpath = "/".join([guard.OWN_DIR, "quarantine", run_id, rel]) \
            if replaces else ""
        files.append({"volume_id": vol["id"], "path": rel,
                      "status": res["status"], "detail": res.get("detail"),
                      "sha256": want.get("sha256"), "size": want.get("size"),
                      "source_volume_id": vid, "source_path": path,
                      "candidates": "; ".join(notes),
                      "replaces_sha256": replaces,
                      "quarantine_path": qpath})
        if vid:
            copies.append({"sha256": want.get("sha256"),
                           "size": want.get("size"),
                           "source_volume_id": vid, "source_path": path,
                           "dest_volume_id": vol["id"], "dest_path": rel,
                           "renamed": "", "rename_reason": "",
                           "placed_by": "repair: %s" % res["status"],
                           "release_id": "", "kind": "",
                           "replaces_sha256": replaces})
    no_source = [f for f in files if not f["source_volume_id"]]
    if no_source:
        blockers.append("%d files have no healthy copy connected: connect "
                        "the backup or the drive they came from, and verify "
                        "again" % len(no_source))
    if unmeasured:
        blockers.append("%d files differ in size, from a --quick verify, so "
                        "their bytes weren't checksummed: run a full verify "
                        "for a plan that can replace them" % unmeasured)
    if not {r["volume_id"] for r in records} - {vol["id"]}:
        blockers.append("no record folder on a drive other than %s"
                        % vol["alias"])
    vol_rows = [{"volume_id": v["id"], "alias": v.get("alias"),
                 "role": v.get("role"), "label": v.get("label"),
                 "serial": v.get("serial"), "filesystem": v.get("fs_type"),
                 "replica_of": v.get("replica_of"),
                 "added": v.get("added")} for v in vols]
    planned = sum(int(c["size"] or 0) for c in copies)
    free = plan.free_space(mount)
    meta = {"format": plan.FORMAT, "kind": "repair", "run_id": run_id,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tool": {"cratedigger": plan.tool_version(),
                     "python": sys.version.split()[0]},
            "layout": None,
            "destination": {"volume_id": vol["id"], "alias": vol["alias"],
                            "connected": True, "mount": mount,
                            "free_bytes": free, "bytes_planned": planned,
                            "fits_with_5_percent_spare":
                            planned * (1 + plan.SPARE) <= free},
            "sources": sorted({c["source_volume_id"] for c in copies}),
            "inputs": {"verify_report": {
                "path": report_path,
                "sha256": plan.sha256_file(report_path)}},
            "counts": {"files": len(files), "copy": len(copies),
                       "quarantine": sum(1 for f in files
                                         if f["replaces_sha256"]
                                         and f["source_volume_id"])},
            "records": records, "executable": not blockers,
            "not_executable_because": blockers, "notes": []}
    sheets = [
        ("volumes.csv", plan.csv_bytes(plan.VOLUME_COLS, vol_rows)),
        ("files.csv", plan.csv_bytes(REPAIR_FILE_COLS, files)),
        ("copies.csv", plan.csv_bytes(REPAIR_COPY_COLS, copies)),
        ("duplicates.csv", plan.csv_bytes(plan.DUP_COLS, [])),
        ("plan.json", (json.dumps(meta, indent=1, ensure_ascii=False,
                                  sort_keys=True) + "\n").encode("utf-8"))]
    sums = "".join("%s  %s\n" % (plan.sha256_bytes(b), n) for n, b in sheets)
    sheets.append((plan.SUMS, sums.encode("ascii")))
    problems = []
    for t in targets:
        plan.write_run(t, sheets)
        problems += ["%s: %s" % (t, p) for p in plan.verify_run(t)]
    return run_id, meta, files, problems


def write_report(out, vid, report):
    folder = os.path.join(out, "verify")
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(100):
        path = os.path.join(folder, "%s-%s%s.json" % (
            vid, stamp, "" if n == 0 else "-%d" % n))
        try:
            with open(path, "x", encoding="utf-8") as fh:
                json.dump(report, fh, indent=1, ensure_ascii=False,
                          sort_keys=True)
                fh.write("\n")
            return path
        except FileExistsError:
            continue
    sys.exit("could not name the report in %s" % folder)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--volume", required=True, metavar="ALIAS")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--quick", action="store_true")
    mode.add_argument("--sample", type=float, metavar="PERCENT")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    cfg_path = os.path.abspath(args.config)
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    vols = cfg.get("volumes") or []
    hints = {}
    for v in vols:
        hints.setdefault(v["id"], []).append(v.get("last_mount"))
    out = os.path.abspath(args.out)
    vol = next((v for v in vols if v.get("alias") == args.volume), None)
    if not vol:
        sys.exit("no registered volume %r" % args.volume)
    if vol.get("role") not in guard.COPY_ROLES + ("backup",):
        sys.exit("%s is a %s volume; verify checks copy volumes and "
                 "backups" % (vol["alias"], vol.get("role")))
    mount = volumes.where(vol["id"], [vol.get("last_mount")])
    if not mount:
        sys.exit("%s is not connected" % vol["alias"])

    ledger_from = vol
    if vol.get("role") == "backup":
        prim = next((v for v in vols if v.get("alias") == vol.get(
            "replica_of") and v.get("role") == "primary"), None)
        if not prim:
            sys.exit("%s is a backup of %r, which is not a registered "
                     "primary" % (vol["alias"], vol.get("replica_of")))
        pm = volumes.where(prim["id"], [prim.get("last_mount")])
        if pm and os.path.exists(copier.ledger_path(pm)):
            ledger_from, lpath = prim, copier.ledger_path(pm)
        else:
            lpath = copier.ledger_path(mount)
            print("note: %s is not connected; checking against the "
                  "backup's own copy of its ledger" % prim["alias"])
    else:
        lpath = copier.ledger_path(mount)
    if not os.path.exists(volumes.long_path(lpath)):
        sys.exit("no ledger at %s: nothing has been copied there" % lpath)
    ledger = copier.read_ledger(lpath)

    paths = sorted(ledger)
    mode_name = "quick" if args.quick else "full"
    if args.sample is not None:
        if not 0 < args.sample <= 100:
            sys.exit("--sample is a percentage, above 0 and at most 100")
        mode_name = "sample"
        k = max(1, int(math.ceil(len(paths) * args.sample / 100.0)))
        paths = sorted(random.Random(args.seed).sample(paths,
                                                       min(k, len(paths))))
    started, started_ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"), time.time()
    results = {}
    for rel in paths:
        try:
            guard.check_rel(rel)
        except guard.Refused as e:
            results[rel] = {"status": "unsafe path", "detail": str(e)}
            continue
        full = os.path.join(mount, *rel.split("/"))
        results[rel] = check_file(full, rel, ledger[rel], vol["id"],
                                  args.quick)
    extra = extras(mount, ledger)
    counts = {}
    for r in results.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    report = {"format": FORMAT, "volume_id": vol["id"],
              "alias": vol["alias"], "role": vol.get("role"),
              "mount": mount, "mode": mode_name, "started": started,
              "started_ts": started_ts,
              "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "ledger": {"volume_id": ledger_from["id"],
                         "alias": ledger_from.get("alias"), "path": lpath,
                         "sha256": plan.sha256_file(volumes.long_path(lpath)),
                         "files": len(ledger)},
              "results": results, "extra": extra, "counts": counts}
    rpath = write_report(out, vol["id"], report)
    print("verify %s (%s, %s): %d files checked against %s's ledger" % (
        vol["alias"], vol.get("role"), mode_name, len(results),
        ledger_from.get("alias")))
    for k in sorted(counts):
        print("  %-20s %d" % (k, counts[k]))
    for rel in paths:
        r = results[rel]
        if r["status"] not in ("ok", "present"):
            print("  %s: %s%s" % (r["status"], rel,
                                  (" (%s)" % r["detail"])
                                  if r.get("detail") else ""))
    for e in extra[:20]:
        print("  %s: %s" % (e["status"], e["path"]))
    if len(extra) > 20:
        print("  ... and %d more not in the ledger" % (len(extra) - 20))
    print("report: %s" % rpath)
    bad = [(rel, ledger[rel], results[rel]) for rel in paths
           if results[rel]["status"] in BAD + ("size differs",)]
    if bad and vol.get("role") in guard.COPY_ROLES:
        run_id, meta, files, problems = repair_plan(
            cfg, cfg_path, out, vol, mount, rpath, bad, vols, hints)
        print("repair plan %s: %d files" % (run_id, len(files)))
        for f in files:
            print("  %s %s <- %s" % (f["status"], f["path"],
                                     f["candidates"] or "no copy found"))
            if f["replaces_sha256"] and f["source_volume_id"]:
                print("    the file there now moves to %s"
                      % f["quarantine_path"])
        if meta["executable"]:
            print("executable: cratedigger copy --plan %s --execute"
                  % run_id)
        else:
            print("not executable yet:")
            for b in meta["not_executable_because"]:
                print("  - %s" % b)
        for p in problems:
            print("  record problem: %s" % p)
    elif bad:
        print("%s is a backup: cratedigger never writes it. Repair the "
              "NAS if it is damaged too, then let the NAS's backup job "
              "refresh this drive." % vol["alias"])
    unsure = [rel for rel in paths
              if results[rel]["status"] not in ("ok", "present")]
    return 1 if unsure else 0


if __name__ == "__main__":
    sys.exit(main())
