"""What copying would do, written down before anything is copied.

    python plan.py --config cratedigger.json --out output [--to ALIAS]
    python plan.py --check output/plan/<run-id>

Reads the merged catalogue (library.json), each source drive's census,
probe and checksums (the files beside its raw_probe.jsonl), and
duplicates_decisions.csv when there is one. Writes one run folder of sheets
and nothing else: no drive is written, and none is read but for the names
of the destination's top-level folders. Files under a drive's "leave_out"
paths in cratedigger.json are skipped first; the catalogue must have been
built with the same paths, or the plan refuses.

  volumes.csv     every registered drive
  files.csv       every file the census found on every source drive, once:
                  copy, duplicate (of a file that is copied) or skipped, with
                  the reason
  copies.csv      each file to be placed on the destination, its path there,
                  and every change to its name, with the reason
  duplicates.csv  each file not copied because its keeper is, with the rung
                  and who confirmed it
  plan.json       the inputs and their checksums, counts, bytes, the record
                  folders, and whether the plan can be executed, or why not
  SHA256SUMS.txt  the checksum of each of the above (`sha256sum -c` reads it)

The run folder is the restore record (CONTRIBUTING rule 4). It goes to
output/plan/<run-id>/, the working copy, and to every folder listed under
"records" in cratedigger.json. Those must be outside the output folder and
not on a source, backup or scratch drive. Each copy is read back and checked
against SHA256SUMS.txt. A run folder is written once and never edited; the
tool refuses a run ID that exists anywhere. The copier checks the run
folder against SHA256SUMS.txt and refuses one that changed, so to change what
is copied, change the inputs (duplicates_decisions.csv) and plan again.

To restore a source drive by hand: take its rows of files.csv, and copy
each file back from dest_path on the destination (or, for a duplicate, from
keeper_dest_path). sha256 confirms the original where the bytes are kept:
copies and rung 1 duplicates. A rung 2 or 3 duplicate restores its keeper,
whose checksum is keeper_sha256.

Layout: "layout" in cratedigger.json, by default
{album_artist}/{year} - {album}{edition}/{original_file}. Values come from
the tags, never guessed: an album artist or album title is used only when
every track carries the same one (the album artist falls back to the artist
when every track has the same artist). An album without them goes to
_Unsorted/{volume_alias}/{original_folder}/. original_folder is the folder's
path below what the census listed: the drive's root, or the --folder given
to census, so a home folder's path doesn't become part of the library's.
File names are kept, made safe for NTFS, exFAT and SMB only where needed,
and every change is logged.
"""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import unicodedata
from collections import defaultdict

import census
import identity
import rowstore
import volumes

VERSION = 1
FORMAT = "cratedigger-plan/%d" % VERSION
SUMS = "SHA256SUMS.txt"
DEFAULT_LAYOUT = "{album_artist}/{year} - {album}{edition}/{original_file}"
FILE_FORMS = ("{original_file}", "{track:02} - {title}")
MAX_PATH = 240          # characters, relative to the destination's root
MAX_ALBUM = 200         # leaves room for the file name
SPARE = 0.05
NOT_WRITTEN = ("source", "backup", "scratch")
FREE_ENV = "CRATEDIGGER_TEST_FREE_BYTES"     # tests: pretend this is free
BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)
TOKEN = re.compile(r"\{(album_artist|album|year|edition|composer|"
                   r"volume_alias|original_folder|original_file|title|"
                   r"track:02)\}")

VOLUME_COLS = ["volume_id", "alias", "role", "label", "serial", "filesystem",
               "replica_of", "added", "census_files", "census_bytes"]
FILE_COLS = ["volume_id", "path", "kind", "size", "mtime", "sha256",
             "audio_md5", "status", "reason", "release_id", "dest_volume_id",
             "dest_path", "keeper_volume_id", "keeper_path",
             "keeper_dest_path", "keeper_sha256", "rung", "note"]
COPY_COLS = ["sha256", "size", "source_volume_id", "source_path",
             "dest_volume_id", "dest_path", "renamed", "rename_reason",
             "placed_by", "release_id", "kind"]
DUP_COLS = ["volume_id", "path", "sha256", "audio_md5", "keeper_volume_id",
            "keeper_path", "keeper_sha256", "keeper_dest_path", "rung",
            "cluster", "confirmed_by"]


# ------------------------------------------------------------ small parts

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def csv_bytes(cols, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in cols})
    return ("﻿" + buf.getvalue()).encode("utf-8")


def read_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def safe_component(name):
    """(name, [reasons]) made storable on NTFS, exFAT and SMB."""
    why = []
    new = unicodedata.normalize("NFC", name)
    if new != name:
        why.append("Unicode normalised to NFC")
    fixed = BAD.sub("_", new)
    if fixed != new:
        why.append('characters NTFS, exFAT and SMB reject (\\ / : * ? " '
                   '< > |) replaced with _')
    new = fixed
    stripped = new.rstrip(" .")
    if stripped != new:
        why.append("trailing dots or spaces removed")
    new = stripped or "_"
    if RESERVED.match(new):
        new = "_" + new
        why.append("a name Windows reserves")
    return new, why


SEP = re.compile(r"[\\/]")
COMPANION = ("image", "sidecar", "playlist")


def fold_name(name):
    """NAME without accents or case: where two spellings of one name meet."""
    d = unicodedata.normalize("NFKD", name)
    return "".join(c for c in d if not unicodedata.combining(c)).casefold()


def spellings(counts, existing):
    """{folded name: the spelling to use}. COUNTS is {spelling: releases};
    EXISTING, the destination's top-level folder names, wins, so drives
    planned at different times meet in one folder. Otherwise the spelling
    with the most accented letters, then the most releases."""
    best = {}
    for name in existing:
        best.setdefault(fold_name(name), (2, 0, 0, name))
    for name, n in counts.items():
        key = (1, sum(1 for c in name if ord(c) > 127), n, name)
        k = fold_name(name)
        if best.get(k, (0,))[0] < 2 and key > best.get(k, (0,)):
            best[k] = key
    return {k: v[3] for k, v in best.items()}


def census_scope(vdir):
    """The folder the census listed, relative to the drive: "" for all."""
    try:
        with open(os.path.join(vdir, "census.summary.json"),
                  encoding="utf-8") as fh:
            return json.load(fh).get("root") or ""
    except (OSError, ValueError):
        return ""


def top_folders(mount):
    """The destination's top-level folders, read only; [] if unreadable."""
    try:
        return sorted(n for n in os.listdir(mount)
                      if not n.startswith((".", "_"))
                      and os.path.isdir(os.path.join(mount, n)))
    except OSError:
        return []


ART_DIR = re.compile(r"(?<![a-z0-9])(scans?|artworks?|covers?|booklets?|"
                     r"inlays?|images?|jpe?gs?|pngs?|tiffs?)(?![a-z0-9])"
                     r"|^art$", re.I)


def adoptable(path, kind, rel, containers, root=""):
    """Whether a file that isn't audio is copied with album REL, the
    deepest album folder above it. Only an album's own files go with it:
    those in its folder; pictures, sidecars and playlists one folder down;
    and pictures at any depth in an art folder (Scans, Artwork, Covers,
    Booklet, Images...). A picture deeper in any other folder stays, so a
    stray track above a photo collection doesn't take the photos into the
    music share; retire-check lists it. A folder that holds other albums
    keeps only the pictures, sidecars and playlists directly in it. Loose
    tracks in the root the census listed (ROOT, "" for the whole drive)
    keep only the files beside them, so they don't hand the drive's
    documents and photos to the music share."""
    here = os.path.dirname(path) == rel["path"]
    if rel["path"] in containers:
        return here and kind in COMPANION
    if here:
        return True
    if rel["path"] in ("", root):
        return False
    inner = path[len(rel["path"]) + 1:]
    if inner.count("/") == 1:
        return kind in COMPANION
    return kind == "image" and bool(ART_DIR.search(inner.split("/")[0]))


def shorten(name, limit, original):
    """NAME cut to LIMIT characters with a short hash of ORIGINAL."""
    stem, ext = os.path.splitext(name)
    if len(ext) > 12:
        stem, ext = name, ""
    tag = " ~" + hashlib.sha1(original.encode("utf-8")).hexdigest()[:6]
    keep = max(1, limit - len(tag) - len(ext))
    return stem[:keep].rstrip(" .") + tag + ext


def suffixed(name, n, is_file):
    stem, ext = os.path.splitext(name) if is_file else (name, "")
    return "%s (%d)%s" % (stem, n, ext)


def year_of(v):
    m = re.search(r"(1[89]\d{2}|20[0-4]\d)", str(v or ""))
    return int(m.group(1)) if m else None


def tag(tags, *names):
    low = {str(k).lower().strip(): v for k, v in (tags or {}).items()}
    for n in names:
        v = low.get(n)
        if v is not None and str(v).strip():
            return re.sub(r"\s+", " ", str(v)).strip()
    return None


def unanimous(values):
    """The value every item has, or None."""
    if not values or any(v is None for v in values):
        return None
    return values[0] if all(v == values[0] for v in values) else None


# --------------------------------------------------------------- layout

def album_values(rel, probe):
    """Layout values for release REL from its tracks' tags, and sources."""
    tags = [(probe.get(t["path"]) or {}).get("tags") or {}
            for t in rel["tracks"]]
    vals, src = {}, {}
    aa = unanimous([tag(t, "album_artist", "albumartist", "album artist")
                    for t in tags])
    if aa:
        vals["album_artist"], src["album_artist"] = aa, "tags: album artist"
    else:
        a = unanimous([tag(t, "artist") for t in tags])
        if a:
            vals["album_artist"] = a
            src["album_artist"] = "tags: the artist of every track"
    al = unanimous([tag(t, "album") for t in tags])
    if al:
        vals["album"], src["album"] = al, "tags: album"
    co = unanimous([tag(t, "composer") for t in tags])
    if co:
        vals["composer"], src["composer"] = co, "tags: composer"
    years = {year_of(tag(t, "date", "year")) for t in tags} - {None}
    if len(years) == 1:
        vals["year"], src["year"] = years.pop(), "tags: date"
    elif (rel.get("folder_hints") or {}).get("year"):
        vals["year"] = rel["folder_hints"]["year"]
        src["year"] = "folder name"
    vals["edition"] = ""        # the catalogue knows no editions yet
    return vals, src


def fill(template, vals):
    if not vals.get("year"):
        template = template.replace("{year} - ", "").replace("{year}", "")
    return TOKEN.sub(lambda m: str(vals.get(m.group(1).split(":")[0]) or ""),
                     template)


class Placer:
    """Destination paths: safe, unique ignoring case, every change noted."""

    def __init__(self):
        self.dirs = {}          # casefolded folder -> its spelling
        self.albums = {}        # casefolded album folder -> release id
        self.files = {}         # casefolded file path -> (sha256, key)

    def _canon(self, parts, why):
        out = []
        for p in parts:
            cand = "/".join(out + [p])
            key = cand.casefold()
            have = self.dirs.get(key)
            if have is None:
                self.dirs[key] = cand
                out.append(p)
            else:
                if have != cand:
                    why.append("folder spelled as an earlier one: %s" % have)
                out = have.split("/")
        return out

    def album(self, rid, raw_parts):
        why = []
        parts = []
        for p in raw_parts:
            s, w = safe_component(p)
            parts.append(s)
            why += ["%s: %s" % (p, x) for x in w]
        if len("/".join(parts)) > MAX_ALBUM and parts:
            room = MAX_ALBUM - len("/".join(parts[:-1])) - 1
            parts[-1] = shorten(parts[-1], max(20, room), "/".join(raw_parts))
            why.append("album folder shortened to keep the path under %d "
                       "characters" % MAX_PATH)
        parts = self._canon(parts[:-1], why) + parts[-1:]
        base, n = parts[-1], 1
        while True:
            key = "/".join(parts).casefold()
            owner = self.albums.get(key)
            if owner in (None, rid):
                break
            n += 1
            parts[-1] = suffixed(base, n, False)
        if n > 1:
            why.append("album folder already used by another copy; "
                       "suffix (%d) added" % n)
        self.albums["/".join(parts).casefold()] = rid
        self.dirs["/".join(parts).casefold()] = "/".join(parts)
        return parts, why

    def file(self, album_parts, raw_sub, sha, key):
        """(path, [reasons], first_key): first_key is set when an identical
        file already holds this destination."""
        why = []
        sub = []
        for p in raw_sub:
            s, w = safe_component(p)
            sub.append(s)
            why += ["%s: %s" % (p, x) for x in w]
        dirs = self._canon(album_parts + sub[:-1], why)
        name = sub[-1]
        path = "/".join(dirs + [name])
        if len(path) > MAX_PATH:
            room = MAX_PATH - len("/".join(dirs)) - 1
            name = shorten(name, room, "/".join(raw_sub))
            why.append("file name shortened to keep the path under %d "
                       "characters" % MAX_PATH)
        base, n = name, 1
        while True:
            path = "/".join(dirs + [name])
            have = self.files.get(path.casefold())
            if have is None:
                break
            if sha and have[0] == sha:
                return path, why, have[1]
            n += 1
            name = suffixed(base, n, True)
        if n > 1:
            why.append("another file already has this name (ignoring "
                       "case); suffix (%d) added" % n)
        self.files[path.casefold()] = (sha, key)
        return path, why, None


# ------------------------------------------------------------- the plan

def free_space(mount):
    if os.environ.get(FREE_ENV):
        return int(os.environ[FREE_ENV])
    return shutil.disk_usage(mount).free


def find_dest(vols, name):
    if name:
        for v in vols:
            if name in (v.get("alias"), v.get("id")):
                if v.get("role") != "primary":
                    sys.exit("refusing: %s is a %s volume; a plan copies to "
                             "a primary" % (name, v.get("role")))
                return v
        sys.exit("no registered volume %r" % name)
    prim = [v for v in vols if v.get("role") == "primary"]
    if not prim:
        sys.exit("no destination: register the library's volume first, with\n"
                 "  cratedigger volumes add PATH --alias nas --role primary")
    if len(prim) > 1:
        sys.exit("more than one primary volume; choose one with --to ALIAS")
    return prim[0]


def existing_ancestor(path):
    p = path
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def record_folders(cfg, cfg_dir, out, roles):
    """[{path, volume_id}] for "records", refusing any that is unsafe."""
    recs, seen = [], set()
    for p in cfg.get("records") or []:
        full = os.path.abspath(os.path.join(cfg_dir, os.path.expanduser(p)))
        if volumes.inside(full, out):
            sys.exit("refusing record folder %s: it is inside the output "
                     "folder, which is disposable" % full)
        info = volumes.identify(existing_ancestor(full))
        vid = info.get("volume_id")
        if not vid:
            sys.exit("refusing record folder %s: cannot tell which drive it "
                     "is on (%s)" % (full, info.get("error")))
        if roles.get(vid) in NOT_WRITTEN:
            sys.exit("refusing record folder %s: it is on %s, a %s volume, "
                     "which cratedigger never writes" % (full, vid,
                                                         roles[vid]))
        key = os.path.normcase(os.path.realpath(full))
        if key not in seen:
            seen.add(key)
            recs.append({"path": full, "volume_id": vid})
    return recs


def check_output(out, roles):
    info = volumes.identify(existing_ancestor(out))
    if roles.get(info.get("volume_id")) in NOT_WRITTEN:
        sys.exit("refusing: the output folder %s is on %s, a %s volume"
                 % (out, info["volume_id"], roles[info["volume_id"]]))


def load_decisions(path, ident):
    """({cluster: (keeper, by)}, stale, conflicting)."""
    rulings, stale, conflicting = {}, [], []
    if not path or not os.path.exists(path):
        return rulings, stale, conflicting
    known = {c["id"]: c for c in ident.get("release_clusters", [])}
    known.update({c["id"]: c for c in ident.get("review_clusters", [])})
    by_cluster = defaultdict(list)
    for r in read_csv(path):
        if r.get("cluster"):
            by_cluster[r["cluster"]].append(r)
    for cid, rows in sorted(by_cluster.items()):
        keeps = sorted({r.get("release_id") for r in rows
                        if (r.get("choice") or "").strip().lower() == "keep"})
        if not keeps:
            continue
        if cid not in known:
            stale.append({"cluster": cid, "keeper": keeps[0],
                          "why": "this cluster is not in the catalogue any "
                                 "more (it was rebuilt); treated as "
                                 "undecided"})
            continue
        if len(keeps) > 1:
            conflicting.append({"cluster": cid, "keepers": keeps,
                                "why": "more than one copy marked keep; "
                                       "treated as undecided"})
            continue
        if keeps[0] not in known[cid]["releases"]:
            stale.append({"cluster": cid, "keeper": keeps[0],
                          "why": "the copy marked keep has left this "
                                 "cluster; treated as undecided"})
            continue
        by = next((r.get("decided_by") for r in rows
                   if r.get("release_id") == keeps[0]), "") or "you"
        rulings[cid] = (keeps[0], by)
    return rulings, stale, conflicting


def release_of_file(path, folders):
    """The deepest release folder holding PATH, or None."""
    d = os.path.dirname(path)
    if d == "":
        return folders.get("")
    while d:
        if d in folders:
            return folders[d]
        d = os.path.dirname(d)
    return None


def build_plan(args):
    cfg_path = os.path.abspath(args.config)
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg_dir = os.path.dirname(cfg_path)
    out = os.path.abspath(args.out)
    vols = cfg.get("volumes") or []
    roles = {v["id"]: v.get("role") for v in vols}
    alias = {v["id"]: v.get("alias") or v["id"] for v in vols}
    order = {v["id"]: i for i, v in enumerate(vols)}
    dest = find_dest(vols, args.to)
    sources = [v for v in vols if v.get("role") == "source"]
    if not sources:
        sys.exit("no source volumes registered")
    layout = cfg.get("layout") or DEFAULT_LAYOUT
    if "/" not in layout or layout.rsplit("/", 1)[1] not in FILE_FORMS:
        sys.exit("layout must end in /{original_file} or "
                 "/{track:02} - {title}: %r" % layout)
    album_t, file_t = layout.rsplit("/", 1)
    check_output(out, roles)
    records = record_folders(cfg, cfg_dir, out, roles)

    run_id = args.run_id or time.strftime("%Y%m%d-%H%M%S")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", run_id):
        sys.exit("a run ID is letters, digits, '.', '_' and '-'")
    targets = [os.path.join(out, "plan", run_id)] + \
        [os.path.join(r["path"], run_id) for r in records]
    for t in targets:
        if os.path.exists(t):
            sys.exit("refusing: %s exists; a run folder is written once"
                     % t)

    man_path = os.path.abspath(args.manifest or
                               os.path.join(out, "library.json"))
    if not os.path.exists(man_path):
        sys.exit("no catalogue at %s -- run: cratedigger build" % man_path)
    with open(man_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    ident = manifest.get("identity") or {}
    man_vols = {v["volume_id"]: v for v in manifest.get("volumes", [])}

    blockers, notes = [], []
    inputs = {"config": {"path": cfg_path, "sha256": sha256_file(cfg_path)},
              "manifest": {"path": man_path,
                           "sha256": sha256_file(man_path)},
              "volumes": {}}

    # ---- each source drive's census, probe and checksums
    data = {}
    for v in sources:
        vid = v["id"]
        mv = man_vols.get(vid)
        if not mv:
            sys.exit("%s (%s) is not in the catalogue: scan it and run "
                     "cratedigger build" % (v.get("alias"), vid))
        vdir = os.path.dirname(mv["probe"])
        cen = os.path.join(vdir, "census.jsonl")
        if not os.path.exists(cen):
            sys.exit("no census of %s -- run: cratedigger census --volume %s"
                     % (alias[vid], alias[vid]))
        rows = read_jsonl(cen)
        if any(r.get("volume_id") not in (None, vid) for r in rows):
            sys.exit("refusing: %s is not a census of %s" % (cen, vid))
        try:
            left = volumes.leave_out_paths(v)
        except ValueError as e:
            sys.exit("refusing: %s" % e)
        for q in left:
            if not any(volumes.left_out(r["path"], [q]) for r in rows):
                sys.exit("refusing: %s leaves out %s, which matches nothing "
                         "in its census (case and accents count); check "
                         "leave_out in cratedigger.json" % (alias[vid], q))
        built = sorted((manifest.get("left_out") or {}).get(vid) or [])
        if built != left:
            sys.exit("refusing: the catalogue was built leaving out %s on "
                     "%s, but cratedigger.json leaves out %s. Duplicates "
                     "were found without that setting -- run: cratedigger "
                     "build" % (", ".join(built) or "nothing", alias[vid],
                                ", ".join(left) or "nothing"))
        hpath = os.path.join(vdir, "hashes.jsonl")
        data[vid] = {
            "left_out": left,
            "scope": census_scope(vdir),
            "census": rows,
            "probe": rowstore.read_by_path(mv["probe"]),
            "hashes": rowstore.read_by_path(hpath),
        }
        inputs["volumes"][vid] = {
            name: {"path": p, "sha256": sha256_file(p)}
            for name, p in (("census", cen), ("probe", mv["probe"]),
                            ("hashes", hpath)) if os.path.exists(p)}
        if not os.path.exists(hpath):
            blockers.append("%s has no checksums -- run: cratedigger hash "
                            "--volume %s --all" % (alias[vid], alias[vid]))

    # ---- which copy of each cluster is kept
    dec_path = args.decisions or os.path.join(out, "duplicates_decisions.csv")
    rulings, stale, conflicting = load_decisions(dec_path, ident)
    if os.path.exists(dec_path):
        inputs["decisions"] = {"path": os.path.abspath(dec_path),
                               "sha256": sha256_file(dec_path)}
    dup_of = {}          # track id -> (keeper track id, rung, cluster, by)
    keepers, undecided = set(), []
    decided = {"decisions": 0, "preselected": 0}
    cluster_keeper = {}
    for c in ident.get("release_clusters", []):
        if c["id"] in rulings:
            keeper, by = rulings[c["id"]]
            by = "duplicates_decisions.csv (%s)" % by
            decided["decisions"] += 1
        elif c.get("preselect"):
            keeper = c["keeper"]
            by = "preselected at rung %s: %s" % (c["rung"],
                                                c.get("keeper_reason") or "")
            decided["preselected"] += 1
        else:
            undecided.append(c["id"])
            continue
        keepers.add(keeper)
        cluster_keeper[c["id"]] = keeper
        d = identity.duplicates_for(manifest, c["id"], keeper)
        for x in d["duplicates"]:
            dup_of[x["track"]] = (x["of"], x["rung"], c["id"], by)
    for c in ident.get("review_clusters", []):
        if c["id"] in rulings:
            keepers.add(rulings[c["id"]][0])
            cluster_keeper[c["id"]] = rulings[c["id"]][0]

    # ---- the catalogue, by drive and path
    src_ids = {v["id"] for v in sources}
    releases = [r for r in manifest.get("releases", [])
                if r["volume_id"] in src_ids]
    rel_by_id = {r["release_id"]: r for r in releases}
    track_at, track_by_id = {}, {}
    folders = defaultdict(dict)
    for r in releases:
        folders[r["volume_id"]][r["path"]] = r
        for t in r["tracks"]:
            track_at[(t["volume_id"], t["path"])] = t
            track_by_id[t["track_id"]] = t

    def sums(vid, row):
        h = data[vid]["hashes"].get(row["path"])
        if h and not h.get("error") and h.get("size") == row.get("size") \
                and h.get("mtime") == row.get("mtime"):
            return h.get("sha256"), h.get("audio_md5")
        return None, None

    # ---- first pass: what each file is
    files = []           # rows of files.csv, in census order per drive
    intents = []         # (release or None, file row) to be copied
    pending = []         # (file row, is audio) not yet decided
    copied_rel = set()
    for v in sources:
        vid = v["id"]
        for r in data[vid]["census"]:
            row = {"volume_id": vid, "path": r["path"],
                   "kind": "folder" if r.get("dir") else r.get("kind"),
                   "size": r.get("size"), "mtime": r.get("mtime")}
            files.append(row)
            if volumes.left_out(r["path"], data[vid]["left_out"]):
                if not r.get("dir"):
                    row["sha256"], row["audio_md5"] = sums(vid, r)
                row["status"], row["reason"] = "skipped", (
                    "left out by you (leave_out in cratedigger.json): it "
                    "stays on this drive only")
                continue
            if r.get("dir"):
                row["status"] = "skipped"
                row["reason"] = (
                    "unreadable folder: %s" % r["error"] if r.get("error")
                    else "a link, not followed" if r.get("link")
                    else "operating-system folder, not walked"
                    if r.get("kind") == "os_junk"
                    else "folder not walked")
                continue
            row["sha256"], row["audio_md5"] = sums(vid, r)
            if r.get("error"):
                row["status"], row["reason"] = "skipped", \
                    "unreadable: %s" % r["error"]
                continue
            if r.get("link"):
                row["status"], row["reason"] = "skipped", \
                    "a link, not followed"
                continue
            kind = r.get("kind")
            t = track_at.get((vid, r["path"]))
            if kind == "os_junk":
                row["status"], row["reason"] = "skipped", \
                    "operating-system file"
            elif kind == "app_data" and t is None:
                row["status"], row["reason"] = "skipped", (
                    "app data: the Music or iTunes app's own library "
                    "files, not music. Its playlists and play counts stay "
                    "on this drive")
            elif t is not None:
                row["release_id"] = t["release_id"]
                if t["track_id"] in dup_of:
                    of, rung, cid, by = dup_of[t["track_id"]]
                    k = track_by_id[of]
                    row.update(status="duplicate", rung=rung, _keeper=of,
                               _cluster=cid, _by=by,
                               keeper_volume_id=k["volume_id"],
                               keeper_path=k["path"])
                else:
                    copied_rel.add(t["release_id"])
                    intents.append((rel_by_id[t["release_id"]], row))
            elif kind == "archive":
                row["status"], row["reason"] = "skipped", (
                    "archive: not opened. Extract it and plan again, or "
                    "accept leaving it in retire_acceptance.csv")
            elif kind == "video":
                row["status"], row["reason"] = "skipped", (
                    "video: it belongs with your video, not the music "
                    "library, and this plan does not copy it; review it")
            else:
                # decided once it is known which albums are copied
                pending.append((row, census.is_audio_row(r)))
    # files in an album folder go with the album when any of it is copied;
    # a container release (a disc image and its cue) has no tracks
    later = []
    containers = defaultdict(set)   # album folders that hold other albums
    for vid, fs in folders.items():
        for f in fs:
            d = f
            while d:
                d = os.path.dirname(d)
                if d in fs:
                    containers[vid].add(d)
    for row, audio in pending:
        vid = row["volume_id"]
        rel = release_of_file(row["path"], folders[vid])
        if audio:
            row["note"] = "audio the scan did not catalogue"
        if rel is not None and not audio and not adoptable(
                row["path"], row["kind"], rel, containers[vid],
                data[vid]["scope"]):
            row["status"], row["reason"] = "skipped", (
                "not an album's own file (%s): it is outside the album "
                "folders, or in a folder that holds other albums" %
                row["kind"])
            continue
        if rel is None:
            if audio:
                intents.append((None, row))
            else:
                row["status"], row["reason"] = "skipped", (
                    "not in an album folder (%s)" % row["kind"])
            continue
        row["release_id"] = rel["release_id"]
        if rel["release_id"] in copied_rel or not rel["tracks"] or audio:
            intents.append((rel, row))
        else:
            later.append((row, rel))
    by_sha = {}
    for rel, row in intents:
        if row.get("sha256"):
            by_sha.setdefault(row["sha256"], row)
    for row, rel in later:
        twin = by_sha.get(row.get("sha256")) if row.get("sha256") else None
        if twin is not None:
            row.update(status="duplicate", rung=1, _keeper_row=twin,
                       _by="same bytes as a file that is copied",
                       keeper_volume_id=twin["volume_id"],
                       keeper_path=twin["path"])
            continue
        k = rel_by_id.get(cluster_keeper.get(
            (rel.get("identity") or {}).get("cluster")))
        row["status"], row["reason"] = "skipped", (
            "belongs to a copy of an album that is not kept"
            + (" (the keeper is %s:%s)" % (alias.get(k["volume_id"]),
                                           k["path"]) if k else ""))

    unclassified = [f for f in files if not f.get("status")
                    and not any(row is f for _rel, row in intents)]
    for f in unclassified:
        f["status"], f["reason"] = "skipped", "not classified (a bug)"
    if unclassified:
        blockers.append("%d files were not classified" % len(unclassified))
    at = {(f["volume_id"], f["path"]): f for f in files}

    # ---- one spelling per artist and composer, across drives and plans
    dest_mount = volumes.where(dest["id"], [dest.get("last_mount")])
    existing = top_folders(dest_mount) if dest_mount else []
    seen_names = defaultdict(set)
    for rel, _row in intents:
        if rel is None:
            continue
        vals, _src = album_values(rel, data[rel["volume_id"]]["probe"])
        for k in ("album_artist", "composer"):
            if vals.get(k):
                seen_names[SEP.sub("_", vals[k])].add(rel["release_id"])
    spelled = spellings({n: len(r) for n, r in seen_names.items()},
                        existing)

    # ---- second pass: where each copied file goes
    placer = Placer()
    rel_dirs = {}
    unsorted = set()

    def rel_key(rel):
        return (0 if rel["release_id"] in keepers else 1,
                order.get(rel["volume_id"], 99), rel["path"])

    def below(vid, path):
        """PATH below the folder the census of VID listed."""
        top = data[vid]["scope"]
        if top and (path + "/").startswith(top + "/"):
            return path[len(top) + 1:]
        return path

    def album_dir(rel):
        if rel["release_id"] in rel_dirs:
            return rel_dirs[rel["release_id"]]
        vid = rel["volume_id"]
        vals, src = album_values(rel, data[vid]["probe"])
        tag_why = []
        for k in ("album_artist", "album", "composer"):
            v = vals.get(k)
            if v and SEP.search(v):
                vals[k] = SEP.sub("_", v)
                tag_why.append("%s %r: / and \\ replaced with _, so it "
                               "stays one folder" % (k.replace("_", " "), v))
            if k != "album" and vals.get(k):
                want = spelled.get(fold_name(vals[k]), vals[k])
                if want != vals[k]:
                    tag_why.append(
                        "%s spelled %r, as %s" % (
                            k.replace("_", " "), want,
                            "on the destination" if want in existing
                            else "on other albums"))
                    vals[k] = want
        need = [k for k in ("album_artist", "album", "composer")
                if "{%s}" % k in album_t]
        missing = [k for k in need if not vals.get(k)]
        if missing:
            raw = ["_Unsorted", alias[vid]] + \
                [p for p in below(vid, rel["path"]).split("/") if p]
            placed = ("_Unsorted: no %s every track agrees on"
                      % " or ".join(m.replace("_", " ") for m in missing))
            unsorted.add(rel["release_id"])
        else:
            vals["volume_alias"] = alias[vid]
            vals["original_folder"] = below(vid, rel["path"])
            raw = [p for p in fill(album_t, vals).split("/") if p]
            placed = "layout: " + "; ".join(
                "%s from %s" % (k.replace("_", " "), src[k])
                for k in ("album_artist", "album", "year", "composer")
                if k in src and "{%s}" % k in album_t)
        parts, why = placer.album(rel["release_id"], raw)
        if rel["release_id"] not in unsorted:
            why = tag_why + why
        rel_dirs[rel["release_id"]] = (parts, why, placed, vals)
        return rel_dirs[rel["release_id"]]

    intents.sort(key=lambda x: (rel_key(x[0]) if x[0] else (2, order.get(
        x[1]["volume_id"], 99), ""), x[1]["path"]))
    copies = []
    for rel, row in intents:
        vid = row["volume_id"]
        if rel is None:
            raw_album = ["_Unsorted", alias[vid]]
            parts, why = placer.album("loose:" + vid, raw_album)
            placed = "_Unsorted: not in an album folder"
            sub = below(vid, row["path"]).split("/")
            vals = {}
        else:
            parts, why, placed, vals = album_dir(rel)
            why = list(why)
            inner = row["path"][len(rel["path"]) + 1:] if rel["path"] \
                else row["path"]
            sub = inner.split("/")
            t = track_at.get((vid, row["path"]))
            if file_t != "{original_file}" and t and t.get("title") \
                    and t.get("track_number") and rel["release_id"] \
                    not in unsorted:
                ext = os.path.splitext(sub[-1])[1]
                sub[-1] = "%02d - %s%s" % (t["track_number"], t["title"],
                                           ext)
                why.append("named %s by the layout" % file_t)
        path, fwhy, first = placer.file(parts, sub, row.get("sha256"),
                                        (vid, row["path"]))
        if first is not None:
            twin = at[first]
            row.update(status="duplicate", rung=1, _keeper_row=twin,
                       _by="same bytes, same destination",
                       keeper_volume_id=twin["volume_id"],
                       keeper_path=twin["path"])
            continue
        reasons = why + fwhy
        row.update(status="copy", dest_volume_id=dest["id"], dest_path=path)
        copies.append({
            "sha256": row.get("sha256"), "size": row.get("size"),
            "source_volume_id": vid, "source_path": row["path"],
            "dest_volume_id": dest["id"], "dest_path": path,
            "renamed": "yes" if reasons else "",
            "rename_reason": "; ".join(reasons), "placed_by": placed,
            "release_id": row.get("release_id"), "kind": row["kind"]})
        if not row.get("reason"):
            row["reason"] = placed

    # ---- duplicates point at the copy that holds their keeper
    dups = []
    for row in files:
        if row.get("status") != "duplicate":
            continue
        if "_keeper" in row:
            k = track_by_id[row.pop("_keeper")]
            krow = at.get((k["volume_id"], k["path"]))
        else:
            krow = row.pop("_keeper_row")
        while krow is not None and krow.get("status") == "duplicate":
            krow = at.get((krow["keeper_volume_id"], krow["keeper_path"]))
        by = row.pop("_by", "")
        cid = row.pop("_cluster", "")
        if krow is None or krow.get("status") != "copy":
            blockers.append("%s:%s is a duplicate of a file that is not "
                            "copied" % (alias[row["volume_id"]],
                                        row["path"]))
            continue
        row.update(keeper_volume_id=krow["volume_id"],
                   keeper_path=krow["path"],
                   keeper_dest_path=krow["dest_path"],
                   keeper_sha256=krow.get("sha256"))
        row["reason"] = "duplicate at rung %s of %s:%s (%s)" % (
            row["rung"], alias.get(krow["volume_id"]), krow["path"], by)
        dups.append({
            "volume_id": row["volume_id"], "path": row["path"],
            "sha256": row.get("sha256"), "audio_md5": row.get("audio_md5"),
            "keeper_volume_id": krow["volume_id"],
            "keeper_path": krow["path"],
            "keeper_sha256": krow.get("sha256"),
            "keeper_dest_path": krow["dest_path"], "rung": row["rung"],
            "cluster": cid, "confirmed_by": by})

    # ---- what stops it being executed
    no_sum = [c for c in copies if not c["sha256"]]
    if no_sum:
        by_vol = defaultdict(int)
        for c in no_sum:
            by_vol[c["source_volume_id"]] += 1
        for vid, n in sorted(by_vol.items()):
            blockers.append(
                "%d files to copy from %s have no checksum (or changed "
                "since one was made) -- run: cratedigger hash --volume %s "
                "--all" % (n, alias[vid], alias[vid]))
    changed = [t for (vid, p), t in track_at.items()
               if (at.get((vid, p)) or {}).get("size") not in
               (None, t.get("size_bytes"))]
    if changed:
        blockers.append("%d catalogued files have changed since they were "
                        "scanned -- scan again and run cratedigger build"
                        % len(changed))
    missing = [k for k in track_at if k not in at]
    if missing:
        blockers.append("%d catalogued files are not in the census -- run "
                        "the census again" % len(missing))
    planned = sum(c["size"] or 0 for c in copies)
    mount = dest_mount
    free = free_space(mount) if mount else None
    fits = free is not None and planned * (1 + SPARE) <= free
    if mount is None:
        blockers.append("the destination %s is not connected, so its free "
                        "space is unknown" % alias[dest["id"]])
    elif not fits:
        blockers.append("%.2f GB planned (with 5%% to spare) does not fit "
                        "the %.2f GB free on %s" % (
                            planned * (1 + SPARE) / 1e9, free / 1e9,
                            alias[dest["id"]]))
    elsewhere = {r["volume_id"] for r in records} - {dest["id"]}
    if not elsewhere:
        blockers.append(
            "no record folder on a drive other than the destination: add "
            "one to \"records\" in cratedigger.json (the restore record "
            "must be in at least two places on different drives)")
    if stale or conflicting:
        notes.append("%d decisions no longer match the catalogue; those "
                     "clusters are undecided and every copy in them is "
                     "copied" % (len(stale) + len(conflicting)))

    # ---- the sheets
    census_n = defaultdict(lambda: [0, 0])
    for f in files:
        if f["kind"] != "folder":
            census_n[f["volume_id"]][0] += 1
            census_n[f["volume_id"]][1] += f.get("size") or 0
    vol_rows = [{"volume_id": v["id"], "alias": v.get("alias"),
                 "role": v.get("role"), "label": v.get("label"),
                 "serial": v.get("serial"), "filesystem": v.get("fs_type"),
                 "replica_of": v.get("replica_of"), "added": v.get("added"),
                 "census_files": census_n[v["id"]][0]
                 if v["id"] in src_ids else "",
                 "census_bytes": census_n[v["id"]][1]
                 if v["id"] in src_ids else ""} for v in vols]
    status_n = defaultdict(int)
    for f in files:
        status_n[f.get("status")] += 1
    meta = {
        "format": FORMAT, "run_id": run_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tool": {"cratedigger": tool_version(),
                 "python": sys.version.split()[0]},
        "layout": layout,
        "destination": {"volume_id": dest["id"], "alias": alias[dest["id"]],
                        "connected": mount is not None, "mount": mount,
                        "top_folders_seen": existing,
                        "free_bytes": free, "bytes_planned": planned,
                        "fits_with_5_percent_spare": fits},
        "sources": [v["id"] for v in sources],
        "left_out": {vid: data[vid]["left_out"] for vid in data
                     if data[vid]["left_out"]},
        "inputs": inputs,
        "counts": {"files": len(files), "copy": status_n["copy"],
                   "duplicate": status_n["duplicate"],
                   "skipped": status_n["skipped"],
                   "renamed": sum(1 for c in copies if c["renamed"]),
                   "unsorted_albums": len(unsorted)},
        "clusters": {"from_decisions": decided["decisions"],
                     "preselected": decided["preselected"],
                     "undecided": undecided},
        "decisions": {"stale": stale, "conflicting": conflicting},
        "records": records,
        "executable": not blockers,
        "not_executable_because": blockers,
        "notes": notes,
    }
    for f in files:
        for k in [k for k in f if k.startswith("_")]:
            f.pop(k)
    sheets = [
        ("volumes.csv", csv_bytes(VOLUME_COLS, vol_rows)),
        ("files.csv", csv_bytes(FILE_COLS, files)),
        ("copies.csv", csv_bytes(COPY_COLS, copies)),
        ("duplicates.csv", csv_bytes(DUP_COLS, dups)),
        ("plan.json", (json.dumps(meta, indent=1, ensure_ascii=False,
                                  sort_keys=True) + "\n").encode("utf-8")),
    ]
    sums_text = "".join("%s  %s\n" % (sha256_bytes(b), n) for n, b in sheets)
    sheets.append((SUMS, sums_text.encode("ascii")))

    # ---- write the record everywhere, then read every copy back
    written = []
    for t in targets:
        write_run(t, sheets)
        written.append((t, verify_run(t)))
    print("plan %s: %d files on %d source drives" % (
        run_id, len(files), len(sources)))
    print("  copy %d (%.2f GB to %s), duplicate %d, skipped %d; %d renamed,"
          " %d albums to _Unsorted" % (
              status_n["copy"], planned / 1e9, alias[dest["id"]],
              status_n["duplicate"], status_n["skipped"],
              meta["counts"]["renamed"], len(unsorted)))
    print("  clusters: %d from duplicates_decisions.csv, %d preselected, "
          "%d undecided (every copy kept)" % (
              decided["decisions"], decided["preselected"], len(undecided)))
    bad = False
    for t, problems in written:
        print("  record %s: %s" % (t, "verified" if not problems
                                   else "; ".join(problems)))
        bad = bad or bool(problems)
    drives = len({r["volume_id"] for r in records})
    print("  the restore record is in %d record folder%s on %d drive%s, "
          "plus the working copy" % (len(records),
                                     "" if len(records) == 1 else "s",
                                     drives, "" if drives == 1 else "s"))
    for n in notes:
        print("  note: %s" % n)
    if blockers:
        print("not executable yet:")
        for b in blockers:
            print("  - %s" % b)
    else:
        print("executable: review copies.csv and duplicates.csv, then "
              "copy (M6)")
    return 1 if bad else 0


def tool_version():
    init = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "__init__.py")
    try:
        with open(init, encoding="utf-8") as fh:
            m = re.search(r'__version__ = "([^"]+)"', fh.read())
        return m.group(1) if m else None
    except OSError:
        return None


def write_run(target, sheets):
    """Write a run folder once: to a temporary name, then renamed."""
    tmp = target + ".partial"
    if os.path.exists(target) or os.path.exists(tmp):
        sys.exit("refusing: %s exists; a run folder is written once"
                 % target)
    os.makedirs(tmp)
    for name, data in sheets:
        with open(os.path.join(tmp, name), "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    os.rename(tmp, target)


def verify_run(folder):
    """[] when every file listed in SHA256SUMS.txt matches; else problems."""
    sums = os.path.join(folder, SUMS)
    if not os.path.exists(sums):
        return ["no %s" % SUMS]
    problems = []
    with open(sums, encoding="ascii") as fh:
        listed = [line.rstrip("\n").split("  ", 1) for line in fh
                  if line.strip()]
    names = set()
    for digest, name in listed:
        names.add(name)
        p = os.path.join(folder, name)
        if not os.path.exists(p):
            problems.append("%s missing" % name)
        elif sha256_file(p) != digest:
            problems.append("%s changed" % name)
    for name in ("volumes.csv", "files.csv", "copies.csv",
                 "duplicates.csv", "plan.json"):
        if name not in names:
            problems.append("%s not listed in %s" % (name, SUMS))
    return problems


# ---------------------------------------------------------------- check

def check_run(folder, workers=None):
    """The checks a plan must pass before it is executed."""
    folder = os.path.abspath(folder)
    results = []

    def say(ok, what, detail=""):
        results.append(ok)
        print("%s  %s%s" % ("PASS" if ok else "FAIL", what,
                            (": " + detail) if detail else ""))

    problems = verify_run(folder)
    say(not problems, "this copy matches its %s" % SUMS, "; ".join(problems))
    if problems:
        return 1
    with open(os.path.join(folder, "plan.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    with open(os.path.join(folder, SUMS), "rb") as fh:
        mine = fh.read()
    run_id = meta["run_id"]
    good_drives = set()
    for r in meta.get("records") or []:
        p = os.path.join(r["path"], run_id)
        if os.path.normcase(os.path.realpath(p)) == \
                os.path.normcase(os.path.realpath(folder)):
            continue
        probs = verify_run(p) if os.path.isdir(p) else ["missing"]
        if not probs:
            with open(os.path.join(p, SUMS), "rb") as fh:
                if fh.read() != mine:
                    probs = ["differs from this copy"]
        say(not probs, "record copy %s" % p, "; ".join(probs))
        if not probs:
            good_drives.add(r["volume_id"])
    other = good_drives - {meta["destination"]["volume_id"]}
    say(bool(other), "the record is intact on a drive other than the "
        "destination", "%d drive(s)" % len(other))

    if meta.get("kind") == "repair":
        # written by verify: no census behind it, one row per file to repair
        files = read_csv(os.path.join(folder, "files.csv"))
        copies = read_csv(os.path.join(folder, "copies.csv"))
        listed = {f["path"] for f in files if f.get("source_volume_id")}
        dests = [c["dest_path"] for c in copies]
        say(len(dests) == len(set(dests)) and set(dests) == listed
            and all(c["sha256"] for c in copies),
            "a repair plan: each file with a healthy copy is copied once, "
            "with its SHA-256", "%d of %d files" % (len(copies), len(files)))
        blockers = meta.get("not_executable_because") or []
        say(not blockers, "the plan found nothing that stops it",
            "; ".join(blockers))
        print("\n%d/%d checks passed" % (sum(results), len(results)))
        return 0 if all(results) else 1

    files = read_csv(os.path.join(folder, "files.csv"))
    copies = read_csv(os.path.join(folder, "copies.csv"))
    dups = read_csv(os.path.join(folder, "duplicates.csv"))

    # every census file once
    seen = defaultdict(int)
    for f in files:
        seen[(f["volume_id"], f["path"])] += 1
    twice = [k for k, n in seen.items() if n > 1]
    missing, changed_census = [], []
    for vid, ins in (meta["inputs"].get("volumes") or {}).items():
        cen = (ins.get("census") or {})
        if not cen or not os.path.exists(cen["path"]):
            changed_census.append("%s: census missing" % vid)
            continue
        if sha256_file(cen["path"]) != cen["sha256"]:
            changed_census.append("%s: census changed since the plan" % vid)
        for r in read_jsonl(cen["path"]):
            if (vid, r["path"]) not in seen:
                missing.append("%s:%s" % (vid, r["path"]))
    say(not twice and not missing,
        "every census file appears exactly once",
        "twice: %s; missing: %s" % (twice[:3], missing[:3])
        if twice or missing else "%d files" % len(files))
    say(not changed_census, "the census files are the ones planned from",
        "; ".join(changed_census))
    bad_status = [f["path"] for f in files
                  if f["status"] not in ("copy", "duplicate", "skipped")
                  or (f["status"] == "skipped" and not f["reason"])]
    say(not bad_status, "every file is copy, duplicate or skipped with a "
        "reason", str(bad_status[:3]))

    # copies match files, destinations unique
    want = {(f["volume_id"], f["path"]) for f in files
            if f["status"] == "copy"}
    have = defaultdict(int)
    for c in copies:
        have[(c["source_volume_id"], c["source_path"])] += 1
    extra = [k for k in have if k not in want]
    say(not extra and all(n == 1 for n in have.values()),
        "copies.csv rows are files.csv copies, once each",
        "extra: %s" % extra[:3])
    dest_seen = defaultdict(list)
    for c in copies:
        dest_seen[(c["dest_volume_id"], c["dest_path"].casefold())].append(c)
    clash = [k for k, v in dest_seen.items() if len(v) > 1]
    say(not clash, "destinations are unique (ignoring case)",
        str(clash[:3]))
    no_sum = [c["source_path"] for c in copies if not c["sha256"]]
    say(not no_sum, "every file to copy has a SHA-256",
        "%d without" % len(no_sum))

    # duplicates point at copied keepers
    copied = {(c["source_volume_id"], c["source_path"]): c for c in copies}
    orphan = [d["path"] for d in dups
              if (d["keeper_volume_id"], d["keeper_path"]) not in copied
              or copied[(d["keeper_volume_id"], d["keeper_path"])]
              ["dest_path"] != d["keeper_dest_path"]]
    say(not orphan and len(dups) == sum(1 for f in files
                                        if f["status"] == "duplicate"),
        "every duplicate points at a keeper that is copied",
        str(orphan[:3]))

    # space
    dest = meta["destination"]
    planned = sum(int(c["size"] or 0) for c in copies)
    mount = volumes.where(dest["volume_id"], [dest.get("mount")])
    if mount:
        free = free_space(mount)
        say(planned * (1 + SPARE) <= free,
            "it fits the destination with 5% to spare",
            "%.2f GB planned, %.2f GB free" % (planned / 1e9, free / 1e9))
    else:
        say(False, "the destination is connected, to check its space")
    blockers = meta.get("not_executable_because") or []
    say(not blockers, "the plan found nothing that stops it",
        "; ".join(blockers))
    print("\n%d/%d checks passed" % (sum(results), len(results)))
    return 0 if all(results) else 1


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="cratedigger.json")
    ap.add_argument("--out", help="the output folder")
    ap.add_argument("--manifest", default=None,
                    help="library.json (default: OUT/library.json)")
    ap.add_argument("--decisions", default=None,
                    help="duplicates_decisions.csv (default: in OUT)")
    ap.add_argument("--to", default=None,
                    help="the primary volume to copy to (alias or ID)")
    ap.add_argument("--run-id", default=None,
                    help="name the run folder (default: the time)")
    ap.add_argument("--check", default=None, metavar="RUN_FOLDER",
                    help="check a written plan instead of making one")
    args = ap.parse_args()
    if args.check:
        return check_run(args.check)
    if not args.config or not args.out:
        ap.error("--config and --out are needed to make a plan")
    return build_plan(args)


if __name__ == "__main__":
    sys.exit(main())
