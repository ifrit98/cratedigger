"""Say whether an old drive can be retired: yes only when nothing on it
would be lost.

    python retire.py --config cratedigger.json --out OUTPUT --volume tower

It reads the drive's folder listing, the census, the checksums, every plan,
the destination's ledger and the verification reports. It writes only its
to-do sheet in the output folder, and never wipes anything.

The answer is yes only when all of these hold:

- the drive is connected, and its files (paths, sizes and times) are just
  as the census found them, so nothing was added or changed since;
- every file has a SHA-256 (`hash --volume NAME --all`);
- each file, at that SHA-256, is in a plan as copied, or as a duplicate of
  a copied keeper, and the copy (the keeper's, for a duplicate) is in the
  destination's ledger with that checksum;
- that copy was re-hashed and found intact, after it was copied, both on
  the destination and on every registered backup of it. Only a full verify,
  or a sample that drew the file, counts; the latest such result decides,
  so a copy found damaged since is a no;
- each file a plan skipped is listed in `retire_acceptance.csv` (columns
  volume_id, path, reason, and optionally sha256), a sheet you fill in.

When the census listed one folder (`census --folder`), every check covers
that folder only, and a yes says so: the rest of the drive was never
listed, so it is not a yes for the drive.

A rung 2 or 3 duplicate (a retagged or lossy copy) restores as its keeper,
not byte for byte; those are listed. When the answer is no, the
outstanding rows go to `OUTPUT/retire/<alias>-<time>.csv`; fill in `reason`
for the skipped ones you accept, and save them as retire_acceptance.csv.
"""
import argparse
import csv
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import census  # noqa: E402
import copier  # noqa: E402
import guard  # noqa: E402
import plan  # noqa: E402
import verify  # noqa: E402
import volumes  # noqa: E402

TODO_COLS = ["volume_id", "path", "sha256", "status", "why", "reason"]
KEEPER_COLS = ["volume_id", "path", "sha256", "rung", "keeper_dest_path",
               "keeper_sha256"]


def plans_for(out, cfg, cfg_dir, vid):
    """{path: [(created, row, meta)]}, newest first, from every copy plan
    in OUT/plan and in the record folders."""
    folders = {}
    for f in sorted(glob.glob(os.path.join(out, "plan", "*"))):
        folders.setdefault(os.path.basename(f), f)
    for r in cfg.get("records") or []:
        base = os.path.abspath(os.path.join(cfg_dir, os.path.expanduser(r)))
        for f in sorted(glob.glob(os.path.join(base, "*"))):
            folders.setdefault(os.path.basename(f), f)
    rows, warnings = {}, []
    for run_id, f in sorted(folders.items()):
        if not os.path.isfile(os.path.join(f, "plan.json")):
            continue
        probs = plan.verify_run(f)
        if probs:
            warnings.append("plan %s is not used: %s" % (f, "; ".join(probs)))
            continue
        with open(os.path.join(f, "plan.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        if meta.get("format") != plan.FORMAT or meta.get("kind") == "repair":
            continue
        for row in plan.read_csv(os.path.join(f, "files.csv")):
            if row.get("volume_id") == vid:
                rows.setdefault(row["path"], []).append(
                    (meta.get("created") or "", row, meta))
    for v in rows.values():
        v.sort(key=lambda t: t[0], reverse=True)
    return rows, warnings


def latest_rehash(out):
    """{(volume_id, path): (started_ts, status)} from re-hashing runs."""
    got = {}
    for p in sorted(glob.glob(os.path.join(out, "verify", "*.json"))):
        try:
            with open(p, encoding="utf-8") as fh:
                rep = json.load(fh)
        except (OSError, ValueError):
            continue
        if rep.get("format") != verify.FORMAT or \
                rep.get("mode") not in verify.REHASHED:
            continue
        ts = float(rep.get("started_ts") or 0)
        for path, res in (rep.get("results") or {}).items():
            key = (rep.get("volume_id"), path)
            if key not in got or got[key][0] < ts:
                got[key] = (ts, res.get("status"))
    return got


def census_scope(vdir):
    """The folder the census listed, relative to the drive: "" for all."""
    try:
        with open(os.path.join(vdir, "census.summary.json"),
                  encoding="utf-8") as fh:
            return json.load(fh).get("root") or ""
    except (OSError, ValueError):
        return ""


def drive_differences(mount, rows, sub=""):
    """What the drive holds now that the census didn't, or not as it was,
    in the folder SUB the census listed."""
    then = {r["path"]: r for r in rows}
    seen, diffs = set(), []
    top = os.path.join(mount, *sub.split("/")) if sub else mount
    for r in census.walk(volumes.long_path(top), volumes.long_path(mount)):
        p = r["path"]
        seen.add(p)
        old = then.get(p)
        if old is None:
            diffs.append((p, "on the drive, not in the census"))
        elif not r.get("dir") and (r.get("size"), r.get("mtime")) != \
                (old.get("size"), old.get("mtime")):
            diffs.append((p, "changed since the census"))
    for p in sorted(set(then) - seen):
        diffs.append((p, "in the census, gone from the drive"))
    return diffs


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--volume", required=True, metavar="ALIAS")
    ap.add_argument("--acceptance", default=None,
                    help="default: OUT/retire_acceptance.csv")
    args = ap.parse_args()

    cfg_path = os.path.abspath(args.config)
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg_dir = os.path.dirname(cfg_path)
    vols = cfg.get("volumes") or []
    by_id = {}
    for v in vols:
        by_id.setdefault(v["id"], v)
    out = os.path.abspath(args.out)
    vol = next((v for v in vols if v.get("alias") == args.volume), None)
    if not vol:
        sys.exit("no registered volume %r" % args.volume)
    if vol.get("role") != "source":
        sys.exit("%s is a %s volume; retire-check is for source drives"
                 % (vol["alias"], vol.get("role")))
    vid = vol["id"]
    vdir = os.path.join(out, "volumes", vid)
    cen = plan.read_jsonl(os.path.join(vdir, "census.jsonl"))
    if not cen:
        sys.exit("no census of %s -- run: cratedigger census --volume %s"
                 % (vol["alias"], vol["alias"]))
    sums = {r.get("path"): r for r in
            plan.read_jsonl(os.path.join(vdir, "hashes.jsonl"))}
    scope = census_scope(vdir)
    where = "%s, folder %s" % (vol["alias"], scope) if scope \
        else vol["alias"]

    todo, notes = [], []

    def owe(path, sha, status, why):
        todo.append({"volume_id": vid, "path": path, "sha256": sha or "",
                     "status": status, "why": why, "reason": ""})

    mount = volumes.where(vid, [vol.get("last_mount")])
    if not mount:
        owe("", "", "not connected", "connect the drive: retire-check reads "
            "its folder listing to be sure nothing was added since the "
            "census")
    else:
        for p, why in drive_differences(mount, cen, scope):
            owe(p, "", "drive changed", why + ": census and hash the drive "
                "again, then plan")

    acc_path = args.acceptance or os.path.join(out, "retire_acceptance.csv")
    accepted = {}
    if os.path.exists(acc_path):
        for r in plan.read_csv(acc_path):
            if r.get("volume_id") == vid and (r.get("reason") or "").strip():
                accepted[r.get("path")] = r
    by_path, warnings = plans_for(out, cfg, cfg_dir, vid)
    # a plan to a destination not registered here as a copy volume can't be
    # checked, so it doesn't count
    copy_ids = {v["id"] for v in vols if v.get("role") in guard.COPY_ROLES}
    ignored = set()
    for path in list(by_path):
        keep = []
        for t in by_path[path]:
            dest_id = t[2]["destination"]["volume_id"]
            if dest_id in copy_ids:
                keep.append(t)
            else:
                ignored.add((t[2].get("run_id"), dest_id))
        by_path[path] = keep
    for run_id, dest_id in sorted(ignored):
        warnings.append("plan %s copies to %s, which is not registered here "
                        "as a copy volume; not used" % (run_id, dest_id))
    rehash = latest_rehash(out)
    ledgers = {}

    def ledger_of(dest_id):
        if dest_id not in ledgers:
            d = by_id.get(dest_id) or {}
            m = volumes.where(dest_id, [d.get("last_mount")])
            ledgers[dest_id] = copier.read_ledger(copier.ledger_path(m)) \
                if m else None
        return ledgers[dest_id]

    def held(dest_id, path, sha):
        """None when the copy is safe on the destination and its backups;
        else why not."""
        dest = by_id.get(dest_id) or {}
        name = dest.get("alias") or dest_id
        led = ledger_of(dest_id)
        if led is None:
            return "%s is not connected, so its ledger can't be read" % name
        row = led.get(path)
        if not row or row.get("sha256") != sha:
            return "not copied to %s yet: run the copy" % name
        copied = float(row.get("copied_ts") or 0)
        backups = [b for b in vols if b.get("role") == "backup"
                   and b.get("replica_of") == dest.get("alias")]
        if not backups:
            return "no backup of %s is registered" % name
        for v in [dest] + backups:
            ts, status = rehash.get((v["id"], path), (0, None))
            if status is None or ts <= copied:
                return "not verified on %s since it was copied: run " \
                       "cratedigger verify --volume %s" % (
                           v.get("alias"), v.get("alias"))
            if status != "ok":
                return "%s on %s at the last verify" % (status,
                                                        v.get("alias"))
        return None

    keepers = []
    for r in cen:
        path = r["path"]
        if r.get("dir"):
            sha = ""
        else:
            h = sums.get(path) or {}
            sha = h.get("sha256")
            if not sha or (h.get("size"), h.get("mtime")) != \
                    (r.get("size"), r.get("mtime")):
                owe(path, sha, "no checksum", "run: cratedigger hash "
                    "--volume %s --all" % vol["alias"])
                continue
        rows = [t for t in by_path.get(path, [])
                if (t[1].get("sha256") or "") == (sha or "")]
        if not rows:
            owe(path, sha, "not planned", "not in any plan at its current "
                "checksum: plan again")
            continue
        first_why = None
        for _created, row, meta in rows:
            st = row.get("status")
            if st == "skipped":
                a = accepted.get(path)
                if a and (not a.get("sha256") or a["sha256"] == sha):
                    first_why = None
                    break
                why = "skipped (%s): accept it in retire_acceptance.csv, " \
                      "or copy it" % row.get("reason")
            elif st == "copy":
                why = held(row.get("dest_volume_id")
                           or meta["destination"]["volume_id"],
                           row.get("dest_path"), sha)
            elif st == "duplicate":
                why = held(meta["destination"]["volume_id"],
                           row.get("keeper_dest_path"),
                           row.get("keeper_sha256"))
                if why is None and row.get("rung") not in ("", "1", None):
                    keepers.append({"volume_id": vid, "path": path,
                                    "sha256": sha, "rung": row.get("rung"),
                                    "keeper_dest_path":
                                    row.get("keeper_dest_path"),
                                    "keeper_sha256":
                                    row.get("keeper_sha256")})
            else:
                why = "status %r in plan %s" % (st, meta.get("run_id"))
            if why is None:
                first_why = None
                break
            if first_why is None:
                first_why = (st, why)
        else:
            owe(path, sha, first_why[0], first_why[1])

    for w in warnings:
        print("warning: %s" % w)
    folder = os.path.join(out, "retire")
    os.makedirs(folder, exist_ok=True)
    stamp = "%s-%s" % (vol["alias"], time.strftime("%Y%m%d-%H%M%S"))
    if keepers:
        kpath = os.path.join(folder, stamp + "-restores-as-keeper.csv")
        with open(kpath, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=KEEPER_COLS)
            w.writeheader()
            w.writerows(keepers)
    if not todo:
        print("retire-check %s: yes. Every file is copied, or a duplicate "
              "of a copy, verified on the destination and its backup "
              "since, or accepted as left out." % where)
        if scope:
            print("  This covers %s only. The rest of the drive was never "
                  "listed: this is not a yes for the drive." % scope)
        if keepers:
            print("  %d files are retagged or lossy duplicates: they "
                  "restore as their keeper, not byte for byte; listed in %s"
                  % (len(keepers), kpath))
        print("  Nothing was wiped; that is yours to do.")
        return 0
    sheet = os.path.join(folder, stamp + ".csv")
    with open(sheet, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=TODO_COLS)
        w.writeheader()
        w.writerows(todo)
    kinds = {}
    for t in todo:
        kinds[t["status"]] = kinds.get(t["status"], 0) + 1
    print("retire-check %s: no. %d files outstanding: %s" % (
        where, len(todo),
        ", ".join("%s %d" % kv for kv in sorted(kinds.items()))))
    for t in todo[:20]:
        print("  %s: %s" % (t["path"] or "(drive)", t["why"]))
    if len(todo) > 20:
        print("  ... and %d more" % (len(todo) - 20))
    print("to-do sheet: %s" % sheet)
    return 1


if __name__ == "__main__":
    sys.exit(main())
