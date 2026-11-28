"""Which files are the same music, and which copy to keep.

Run by build.py when its volumes have checksums (hashes.jsonl beside their
raw_probe.jsonl); the result is the manifest's "identity" section. It
changes nothing on any drive and deletes nothing: it records what is a
duplicate of what, for the planner and for review.

The ladder, strongest first:

  1 same bytes       equal sha256
  2 same audio       equal FLAC header MD5 where both FLACs were verified
                     against it, or equal audio_md5 where both are exact
                     (lossless), or lossy copies decoded by one ffmpeg version
  3 same recording   Chromaprint similarity of 0.90 or more at the best
                     alignment within 3 frames, between tracks within 2 s in
                     length (needs fingerprints.jsonl; see below)
  4 same release?    same track count (3 or more), each track within 5 s,
                     sharing no recording: review only
  5 same title       the title clusters build.py has always made: review only

Same-audio groups (rungs 1 and 2) sit inside recording groups (rung 3). Two
groups join at rung 3 only if every fingerprinted member of one matches
every one of the other (up to 8 a side), not just one pair, so similarity
cannot chain a live take to a studio take through a third recording. A damaged file never joins at rung 2: a truncated FLAC
keeps its original's header MD5.

Silent tracks (digital zeros) share checksums across unrelated albums, so
they join same-audio groups but never relate two releases.

Releases are compared as sets of recordings: same, superset, subset or
overlap. Each cluster of related releases gets a keeper from rank_copies,
with the reason. A track of another copy is a duplicate when the keeper
holds the same recording; a track that only the other copies have is kept
once per distinct audio (split_cluster), so a bonus track is never lost to
a better-sounding subset, nor kept only in the worse of two qualities.

The keeper is preselected for review only where that is safe: rungs 1 and 2,
and rung 3 when the keeper holds every recording in the cluster. Nothing is
preselected when the best copy is damaged, when the choice came down to
another copy being damaged (its intact tracks may be the better ones), when
two copies each have tracks the other lacks, or when the choice came down to
a quality flag, whose thresholds are provisional until calibrated on real
recordings.

Which tracks are duplicates depends on the keeper, and a person may choose
another one on the duplicates page. So the page records only which release
is the keeper (keep or other), never "duplicate", and the planner asks
duplicates_for(manifest, cluster, keeper) for the tracks. It applies the same
per-track rule for any keeper. Below rung 3 (review clusters) nothing is a
duplicate, whichever copy is kept.

Every copy's tags and folder hints are merged into the keeper's entry with
their sources; values that disagree are kept side by side as conflicts and
listed in identity_conflicts.csv, a decision sheet. Nothing is resolved
automatically.

fingerprints.jsonl, one row per file, beside the volume's probe, written
by fingerprint.py --volume:

  {"path": "...", "volume_id": "...", "size": N, "mtime": N,
   "duration": seconds, "frames": N, "fpcalc": "1.6.2",
   "raw": base64 of the `fpcalc -raw` integers as little-endian uint32}

fpcalc 1.6.2 prints the integers unsigned (signed only with -signed); pack()
masks them to unsigned either way. It fingerprints the first 120 seconds and
nothing under about 3 seconds, and similarity() needs 8 aligned frames
(about 4.5 seconds), so shorter tracks never match at rung 3. Candidates
must share 3 top-20-bit values in their first 120 frames before they are
compared; that prefilter is tested on synthetic tunes, not yet on real
recordings.
"""
import array
import base64
import hashlib
import json
import os
import sys
from collections import defaultdict

import census
import quality

DEFAULTS = {
    "fingerprint_similarity": 0.90,
    "rung3_seconds": 2.0,
    "rung3_offset": 3,
    "rung4_min_tracks": 3,
    "rung4_seconds": 5.0,
    "prefer_volumes": [],
    "quality_thresholds": {},
}

TIER_RANK = {"DSD": 0, "Hi-Res": 1, "Redbook": 2, "Lossy": 3, "Unknown": 4}
TAG_FIELDS_TRACK = ("title", "artist_raw", "composer_raw", "date",
                    "track_number", "disc_number", "isrc",
                    "musicbrainz_recordingid")
TAG_FIELDS_RELEASE = ("album_artist", "label", "catalog_number", "barcode",
                      "musicbrainz_albumid", "genre_tag_raw")
EVIDENCE_FIELDS = ("title", "album_artist", "release_year", "genre_primary",
                   "genre_tag_raw", "label", "catalog_number")
HINT_FIELDS = ("genre", "year", "collections", "source")

CRITERIA = ("damaged", "quality_flag", "lossless", "tier", "bits", "rate",
            "own_folder", "complete", "rip_log_or_cue", "tags",
            "volume_preference", "path")
REASONS = {
    "damaged": "the other copies are damaged",
    "quality_flag": "the other copies carry a quality flag",
    "lossless": "lossless where the others are lossy",
    "tier": "a higher quality tier",
    "bits": "more bits in use",
    "rate": "a higher sample rate",
    "own_folder": "an album folder of its own, where the others are loose "
                  "tracks in a folder that holds other albums",
    "complete": "it holds more of the cluster's tracks",
    "rip_log_or_cue": "it has a rip log or cue sheet",
    "tags": "fuller tags",
    "volume_preference": "its drive comes first in the preference order",
    "path": "nothing else told them apart; first by path",
}


# ------------------------------------------------------------- helpers

class UnionFind:
    def __init__(self):
        self.parent = {}

    def add(self, x):
        self.parent.setdefault(x, x)

    def find(self, x):
        self.add(x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if rb < ra:
            ra, rb = rb, ra
        self.parent[rb] = ra            # the smaller id leads: deterministic
        return True

    def groups(self):
        out = defaultdict(list)
        for x in self.parent:
            out[self.find(x)].append(x)
        return {k: sorted(v) for k, v in out.items()}


def short_id(prefix, items):
    h = hashlib.sha1("\n".join(sorted(items)).encode("utf-8")).hexdigest()
    return "%s-%s" % (prefix, h[:12])


def unpack(raw):
    """`fpcalc -raw` integers from their base64 little-endian packing."""
    a = array.array("I")
    if a.itemsize != 4:
        a = array.array("L")
    a.frombytes(base64.b64decode(raw))
    if sys.byteorder != "little":
        a.byteswap()
    return list(a)


def pack(ints):
    """The inverse of unpack, for writers and tests."""
    a = array.array("I", [i & 0xFFFFFFFF for i in ints])
    if sys.byteorder != "little":
        a.byteswap()
    return base64.b64encode(a.tobytes()).decode("ascii")


def similarity(a, b, max_offset=3):
    """Share of matching bits at the best alignment within MAX_OFFSET."""
    best = 0.0
    for off in range(-max_offset, max_offset + 1):
        x, y = (a[off:], b) if off >= 0 else (a, b[-off:])
        n = min(len(x), len(y))
        if n < 8:
            continue
        diff = 0
        for p, q in zip(x[:n], y[:n]):
            diff += bin(p ^ q).count("1")     # int.bit_count is 3.10+
        best = max(best, 1.0 - diff / (32.0 * n))
    return best


_zero_md5 = {}


def is_silent(row, channels):
    """True if ROW's audio_md5 is that of digital zeros."""
    samples = row.get("decoded_samples")
    if not row.get("audio_md5") or not samples or not channels:
        return False
    n = samples * int(channels) * 4
    if n > 2 * 1024 ** 3:
        return False
    if n not in _zero_md5:
        h, block = hashlib.md5(), bytes(1 << 20)
        left = n
        while left:
            k = min(left, len(block))
            h.update(block[:k])
            left -= k
        _zero_md5[n] = h.hexdigest()
    return row["audio_md5"] == _zero_md5[n]


def sibling_rows(raw, name):
    path = os.path.join(os.path.dirname(os.path.abspath(raw)), name)
    out = {}
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("path"):
                out[r["path"]] = r
    return out


# --------------------------------------------------------------- the ladder

def audio_groups(tracks, H):
    """Union tracks on rungs 1 and 2. Returns (uf, silent track ids)."""
    uf = UnionFind()
    for t in tracks:
        uf.add(t["track_id"])
    keyed = defaultdict(list)
    for t in tracks:
        h = H.get(t["track_id"])
        if not h or h.get("error"):
            continue
        if h.get("sha256"):
            keyed[("sha", h["sha256"])].append(t["track_id"])
        if h.get("damaged"):
            continue
        if h.get("flac_md5") and h.get("flac_check") == "ok":
            keyed[("flac", h["flac_md5"])].append(t["track_id"])
        if h.get("audio_md5"):
            scope = "exact" if h.get("audio_md5_exact") else \
                "%s/%s" % (h.get("ffmpeg"), h.get("family"))
            keyed[("audio", h["audio_md5"], scope)].append(t["track_id"])
    silent = set()
    channels = {t["track_id"]: t.get("channels") for t in tracks}
    for key, ids in sorted(keyed.items()):
        if len(ids) < 2:
            continue
        if key[0] == "audio":
            for i in ids:
                if is_silent(H[i], channels.get(i)):
                    silent.add(i)
        for i in ids[1:]:
            uf.union(ids[0], i)
    return uf, silent


def recording_groups(tracks, ag, F, cfg):
    """Union same-audio groups on rung 3. Returns (uf, edges)."""
    uf = UnionFind()
    for t in tracks:
        uf.add(ag.find(t["track_id"]))
    fp = {t["track_id"]: F[t["track_id"]] for t in tracks
          if t["track_id"] in F}
    if not fp:
        return uf, []
    dur = {t["track_id"]: t.get("duration_seconds") for t in tracks}
    have = sorted((dur[i], i) for i in fp if dur.get(i) is not None)
    keys = {i: {v >> 12 for v in fp[i][:120]} for i in fp}
    thr, off, span = (cfg["fingerprint_similarity"], cfg["rung3_offset"],
                      cfg["rung3_seconds"])
    memo = {}

    def sim(a, b):
        key = (a, b) if a < b else (b, a)
        if key not in memo:
            memo[key] = similarity(fp[key[0]], fp[key[1]], off)
        return memo[key]
    candidates = []
    for n, (di, i) in enumerate(have):
        for dj, j in have[n + 1:]:
            if dj - di > span:
                break
            if ag.find(i) == ag.find(j) or len(keys[i] & keys[j]) < 3:
                continue
            s = sim(i, j)
            if s >= thr:
                candidates.append((-s, i, j))
    candidates.sort()

    # the fingerprinted tracks of each group, kept up to date as groups
    # merge, so a merge never rescans the library
    members = defaultdict(list)
    for t in sorted(fp):
        members[uf.find(ag.find(t))].append(t)

    edges = []
    for neg, i, j in candidates:
        gi, gj = uf.find(ag.find(i)), uf.find(ag.find(j))
        if gi == gj:
            continue
        # complete linkage: every pair across the two groups must match
        worst = min(sim(a, b) for a in members[gi][:8]
                    for b in members[gj][:8])
        if worst < thr:
            continue                    # i and j match; their groups do not
        uf.union(gi, gj)
        members[uf.find(gi)] = sorted(members.pop(gi) + members.pop(gj))
        edges.append({"a": i, "b": j, "similarity": round(-neg, 4),
                      "weakest_across_groups": round(worst, 4)})
    return uf, edges


# ------------------------------------------------------------- the copies

def track_flags(tid, Q, thresholds):
    q = Q.get(tid)
    if not q or q.get("skipped") or q.get("error"):
        return [], {}
    return quality.flags_for(q, thresholds)


def rank_key(r, ctx):
    """Best first. Each element matches a name in CRITERIA."""
    tids = [t["track_id"] for t in r["tracks"]]
    damaged = any((ctx["H"].get(i) or {}).get("damaged") for i in tids)
    flagged = any(ctx["flags"].get(i) for i in tids)
    fams = {ctx["family"].get(i) for i in tids}
    lossless = 0 if fams <= {"lossless", "dsd"} else (
        1 if fams & {"lossless", "dsd"} else 2)
    bits = [ctx["bits"].get(i) or 0 for i in tids] or [0]
    rates = [t.get("sample_rate") or 0 for t in r["tracks"]] or [0]
    covered = len(ctx["recs_of"][r["release_id"]] & ctx["cluster_recs"])
    sidecar = 1 if (r.get("has_rip_log") or r.get("has_cue")) else 0
    filled = sum(1 for t in r["tracks"] for f in TAG_FIELDS_TRACK
                 if t.get(f) not in (None, "", []))
    filled += sum(1 for f in TAG_FIELDS_RELEASE
                  if r.get(f) not in (None, "", []))
    prefer = ctx["prefer"]
    pref = prefer.index(r["volume_id"]) if r["volume_id"] in prefer \
        else len(prefer)
    return (int(damaged), int(flagged), lossless,
            TIER_RANK.get(r.get("quality_tier"), 5), -min(bits),
            -min(rates), int(r["release_id"] in ctx["holds_albums"]),
            -covered, -sidecar, -filled, pref,
            "%s:%s" % (r["volume_id"], r["path"]))


def holds_albums(releases):
    """IDs of releases whose folder holds another release's folder: loose
    tracks beside albums, which make a worse keeper than an album folder."""
    paths = defaultdict(dict)
    for r in releases:
        paths[r["volume_id"]][r["path"]] = r["release_id"]
    out = set()
    for vid, by_path in paths.items():
        for p in by_path:
            d = p
            while d:
                d = os.path.dirname(d)
                if d in by_path:
                    out.add(by_path[d])
    return out


def rank_copies(rels, ctx):
    """(ordered releases, deciding criterion, reason) for one cluster."""
    keyed = sorted((rank_key(r, ctx), r["release_id"], r) for r in rels)
    order = [k[2] for k in keyed]
    if len(keyed) < 2:
        return order, None, "only copy"
    a, b = keyed[0][0], keyed[1][0]
    crit = next((CRITERIA[n] for n in range(len(a)) if a[n] != b[n]),
                "path")
    return order, crit, REASONS[crit]


def relation(sa, sb):
    if sa == sb:
        return "same"
    if sa > sb:
        return "superset"
    if sa < sb:
        return "subset"
    return "overlap"


def norm(v):
    if isinstance(v, list):
        return tuple(sorted(norm(x) for x in v))
    return str(v).strip().casefold() if v not in (None, "") else None


def merge_evidence(rels, rec_members, track_by_id):
    """Every copy's tags and folder hints, with sources, and conflicts."""
    evidence, conflicts = {}, []

    def add(store, field, value, source):
        if value in (None, "", []):
            return
        slot = store.setdefault(field, {})
        k = norm(value)
        entry = slot.setdefault(k, {"value": value, "sources": []})
        if source not in entry["sources"]:
            entry["sources"].append(source)

    rel_store = {}
    for r in rels:
        src = "%s:%s" % (r["volume_id"], r["path"])
        for f in EVIDENCE_FIELDS:
            add(rel_store, f, r.get(f), src)
        for f in HINT_FIELDS:
            add(rel_store, "folder_" + f, (r.get("folder_hints") or {})
                .get(f), src)
    for field in sorted(rel_store):
        values = sorted(rel_store[field].values(),
                        key=lambda e: (-len(e["sources"]), str(e["value"])))
        evidence[field] = values
        if len(values) > 1:
            conflicts.append({"scope": "release", "field": field,
                              "values": values})
    for rec, tids in sorted(rec_members.items()):
        store = {}
        for tid in tids:
            t = track_by_id[tid]
            add(store, "title", t.get("title"),
                "%s:%s" % (t["volume_id"], t["path"]))
        values = sorted(store.get("title", {}).values(),
                        key=lambda e: (-len(e["sources"]), str(e["value"])))
        if len(values) > 1:
            conflicts.append({"scope": "recording", "recording": rec,
                              "field": "title", "values": values})
    return evidence, conflicts


def per_track(keeper_tracks, other_tracks, rec_of, group_of, group_rung,
              silent, damaged=()):
    """(duplicates, unique) for OTHER_TRACKS against KEEPER_TRACKS.

    A track is a duplicate only if the keeper holds its recording intact; a
    silent track only if the keeper holds the same audio. A track whose only
    match in the keeper is damaged stays unique. split_cluster() applies it
    release by release, for run() and for duplicates_for() alike, so the
    two cannot drift apart.
    """
    damaged = set(damaged)
    by_rec = defaultdict(list)
    for x in sorted(keeper_tracks):
        if x in rec_of:
            by_rec[rec_of[x]].append(x)
    dups, unique = [], []
    for tid in other_tracks:
        mates = [x for x in by_rec.get(rec_of[tid], []) if x not in damaged] \
            if tid in rec_of else []
        if tid in silent:
            mates = [x for x in mates if group_of.get(x) == group_of.get(tid)]
        if not mates:
            unique.append(tid)
            continue
        same = [x for x in mates if group_of.get(x) == group_of.get(tid)]
        of = (same or mates)[0]
        dups.append({"track": tid, "of": of,
                     "rung": group_rung[group_of[tid]] if same else 3})
    return dups, sorted(unique)


def split_cluster(keeper_tracks, others_by_release, maps, damaged=()):
    """(duplicates, unique) for a cluster, its releases after the keeper
    given in rank order as lists of track IDs.

    Each release is matched against the keeper first, exactly as
    per_track() does. What the keeper lacks is then matched against the
    unique tracks of the releases before it, but only for the same audio
    (rungs 1 and 2): a recording the keeper doesn't hold is copied once
    per distinct audio, not once per release. Releases are ranked as
    wholes, so an earlier release may hold a track in worse quality than a
    later one; a rung 3 match there keeps both. run() and duplicates_for()
    both use this.
    """
    kept, dups, unique = [], [], []
    for tracks in others_by_release:
        d1, u1 = per_track(keeper_tracks, tracks, *maps, damaged=damaged)
        d2, u2 = per_track(kept, u1, *maps, damaged=damaged) if kept \
            else ([], u1)
        same = [d for d in d2 if d["rung"] <= 2]
        u2 = sorted(u2 + [d["track"] for d in d2 if d["rung"] > 2])
        dups += d1 + same
        unique += u2
        kept += u2
    return dups, sorted(unique)


def recording_maps(recordings):
    """rec_of, group_of, group_rung and silent, from the recordings list."""
    rec_of, group_of, group_rung, silent = {}, {}, {}, set()
    for r in recordings:
        for n, g in enumerate(r["same_audio"]):
            key = "%s#%d" % (r["id"], n)
            group_rung[key] = g["rung"]
            for t in g["tracks"]:
                rec_of[t] = r["id"]
                group_of[t] = key
        silent.update(r.get("silent_tracks") or [])
    return rec_of, group_of, group_rung, silent


def duplicates_for(manifest, cluster_id, keeper_id):
    """The duplicate and unique tracks of CLUSTER_ID if KEEPER_ID is kept.

    For the planner, which reads the keeper chosen on the duplicates page.
    In a review cluster (rungs 4 and 5) nothing is a duplicate.
    """
    ident = manifest.get("identity") or {}
    rels = {r["release_id"]: r for r in manifest.get("releases", [])}
    cluster = next((c for c in ident.get("release_clusters", [])
                    if c["id"] == cluster_id), None)
    if cluster is None:
        review = next((c for c in ident.get("review_clusters", [])
                       if c["id"] == cluster_id), None)
        if review is None:
            raise KeyError(cluster_id)
        if keeper_id not in review["releases"]:
            raise ValueError("%s is not in %s" % (keeper_id, cluster_id))
        others = [t["track_id"] for rid in review["releases"]
                  if rid != keeper_id for t in rels[rid]["tracks"]]
        return {"duplicates": [], "unique": sorted(others)}
    if keeper_id not in cluster["releases"]:
        raise ValueError("%s is not in %s" % (keeper_id, cluster_id))
    order = cluster.get("ranking") or cluster["releases"]
    others = [[t["track_id"] for t in rels[rid]["tracks"]]
              for rid in order if rid != keeper_id]
    dups, unique = split_cluster([t["track_id"] for t in
                                  rels[keeper_id]["tracks"]], others,
                                 recording_maps(ident.get("recordings", [])),
                                 damaged=cluster.get("damaged") or ())
    return {"duplicates": dups, "unique": unique}


# ------------------------------------------------------------------- run

def run(releases, vols, title_clusters, config=None):
    """The identity section, or None when no volume has checksums."""
    cfg = dict(DEFAULTS)
    cfg.update(config or {})
    tracks = [t for r in releases for t in r["tracks"]]
    track_by_id = {t["track_id"]: t for t in tracks}
    rel_by_id = {r["release_id"]: r for r in releases}
    by_path = {(t["volume_id"], t["path"]): t["track_id"] for t in tracks}

    H, Q, F, sources = {}, {}, {}, {}
    for vid in sorted(vols):
        raw = vols[vid][1]
        got = {}
        for name, store in (("hashes.jsonl", H), ("quality.jsonl", Q),
                            ("fingerprints.jsonl", F)):
            rows = sibling_rows(raw, name)
            got[name.split(".")[0]] = rows is not None
            for path, row in (rows or {}).items():
                if row.get("volume_id") != vid or (vid, path) not in by_path:
                    continue
                tid = by_path[(vid, path)]
                if name == "fingerprints.jsonl":
                    if not row.get("raw") or row.get("error"):
                        continue
                    t = track_by_id[tid]
                    if row.get("size") not in (None, t.get("size_bytes")):
                        continue          # made from another version of it
                    store[tid] = unpack(row["raw"])
                else:
                    store[tid] = row
        sources[vid] = got
    if not H:
        return None

    thresholds = dict(quality.DEFAULTS)
    thresholds.update(cfg["quality_thresholds"] or {})
    flags, measures = {}, {}
    for tid in Q:
        flags[tid], measures[tid] = track_flags(tid, Q, thresholds)
    ctx = {"H": H, "flags": flags, "prefer": list(cfg["prefer_volumes"]),
           "family": {tid: census.codec_family(t.get("codec"))
                      for tid, t in track_by_id.items()},
           "bits": {}, "holds_albums": holds_albums(releases)}
    for tid, t in track_by_id.items():
        eff = (measures.get(tid, {}).get("padded") or {}) \
            .get("effective_bits")
        ctx["bits"][tid] = eff or t.get("bit_depth")

    ag, silent = audio_groups(tracks, H)
    rg, edges = recording_groups(tracks, ag, F, cfg)
    rec_root = {tid: rg.find(ag.find(tid)) for tid in track_by_id}

    # recordings and their same-audio groups
    members = defaultdict(list)
    for tid in sorted(track_by_id):
        members[rec_root[tid]].append(tid)
    rec_id, recordings = {}, []
    for root, tids in sorted(members.items()):
        if len(tids) < 2:
            continue
        rid = short_id("rec", tids)
        rec_id[root] = rid
        inner = defaultdict(list)
        for tid in tids:
            inner[ag.find(tid)].append(tid)
        groups = []
        for g in sorted(inner.values()):
            shas = {(H.get(i) or {}).get("sha256") for i in g}
            groups.append({"rung": 1 if len(shas) == 1 and None not in shas
                           else 2, "tracks": g})
        rung = 3 if len(groups) > 1 else (groups[0]["rung"] if
                                          len(groups[0]["tracks"]) > 1
                                          else 3)
        recordings.append({
            "id": rid, "rung": rung, "tracks": tids, "same_audio": groups,
            "silent": all(t in silent for t in tids),
            "silent_tracks": sorted(t for t in tids if t in silent),
            "fingerprint_matches": [e for e in edges
                                    if e["a"] in tids or e["b"] in tids]})
        for tid in tids:
            track_by_id[tid]["identity"] = {"recording": rid}

    def link_rung(a_tids, b_tids):
        """The rung joining a track of one release to one of another."""
        best = 3
        for a in a_tids:
            for b in b_tids:
                if ag.find(a) == ag.find(b):
                    ha, hb = H.get(a) or {}, H.get(b) or {}
                    r = 1 if ha.get("sha256") and \
                        ha.get("sha256") == hb.get("sha256") else 2
                    best = min(best, r)
        return best

    # releases as sets of recordings, counting the ones no other file
    # holds, so a bonus track makes a superset (silence relates nothing)
    recs_of = {}
    holders = defaultdict(set)
    for r in releases:
        s = set()
        for t in r["tracks"]:
            tid = t["track_id"]
            if tid in silent:
                continue
            root = rec_root[tid]
            if root in rec_id:
                s.add(rec_id[root])
                holders[rec_id[root]].add(r["release_id"])
            else:
                s.add("solo-" + tid)
        recs_of[r["release_id"]] = s
    rec_tracks = defaultdict(lambda: defaultdict(list))
    for root, rid in rec_id.items():
        for tid in members[root]:
            rec_tracks[rid][track_by_id[tid]["release_id"]].append(tid)

    pairs = {}
    for rid in sorted(holders):
        hs = sorted(holders[rid])
        for n, a in enumerate(hs):
            for b in hs[n + 1:]:
                pairs.setdefault((a, b), set()).add(rid)
    ruf = UnionFind()
    rel_pairs = []
    for (a, b), shared in sorted(pairs.items()):
        rung = max(link_rung(rec_tracks[rid][a], rec_tracks[rid][b])
                   for rid in shared)
        rel_pairs.append({"a": a, "b": b, "rung": rung,
                          "relation": relation(recs_of[a], recs_of[b]),
                          "shared": len(shared)})
        ruf.union(a, b)

    maps = recording_maps(recordings)
    clusters, conflict_rows = [], []
    for root, rids in sorted(ruf.groups().items()):
        if len(rids) < 2:
            continue
        rels = [rel_by_id[i] for i in rids]
        cps = [p for p in rel_pairs if p["a"] in rids]
        cluster_recs = set().union(*(recs_of[i] for i in rids))
        ctx["recs_of"], ctx["cluster_recs"] = recs_of, cluster_recs
        order, crit, reason = rank_copies(rels, ctx)
        keeper = order[0]
        kid = keeper["release_id"]
        rung = max(p["rung"] for p in cps)
        covers_all = recs_of[kid] == cluster_recs
        if rank_key(keeper, ctx)[0]:
            pre, why = False, "the best copy is damaged"
        elif crit == "damaged":
            pre, why = False, ("another copy is damaged; its intact tracks "
                               "may be the better ones")
        elif any(p["relation"] == "overlap" for p in cps):
            pre, why = False, "copies each hold tracks the others lack"
        elif crit == "quality_flag":
            pre, why = False, ("decided by a quality flag, whose thresholds "
                               "are not yet calibrated")
        elif rung <= 2:
            pre, why = True, "same audio (rung %d)" % rung
        elif covers_all:
            pre, why = True, "same recordings, and the keeper holds them all"
        else:
            pre, why = False, "the keeper lacks some of the recordings"

        dups, unique = split_cluster(
            [t["track_id"] for t in keeper["tracks"]],
            [[t["track_id"] for t in r["tracks"]] for r in order[1:]], maps,
            damaged=[t["track_id"] for r in rels for t in r["tracks"]
                     if (H.get(t["track_id"]) or {}).get("damaged")])
        for d in dups:
            track_by_id[d["track"]].setdefault("identity", {})[
                "duplicate_of"] = d["of"]
        rec_members = {rid: [x for rr in rids for x in
                             rec_tracks[rid].get(rr, [])]
                       for rid in sorted(cluster_recs)
                       if not rid.startswith("solo-")}
        evidence, conflicts = merge_evidence(rels, rec_members, track_by_id)
        cid = short_id("rel", rids)
        clusters.append({
            "id": cid, "rung": rung, "releases": rids, "pairs": cps,
            "keeper": kid, "ranking": [r["release_id"] for r in order],
            "decided_by": crit, "keeper_reason": reason,
            "preselect": pre, "preselect_reason": why,
            "duplicates": dups, "unique": unique,
            "damaged": sorted(t["track_id"] for r in rels for t in r["tracks"]
                              if (H.get(t["track_id"]) or {}).get("damaged")),
            "flags": {tid: {"flags": flags[tid], "measured": measures[tid]}
                      for r in rels for tid in
                      (t["track_id"] for t in r["tracks"])
                      if flags.get(tid)},
            "evidence": evidence, "conflicts": conflicts})
        keeper["evidence"] = evidence
        for r in rels:
            r["identity"] = {"cluster": cid,
                             "role": "keeper" if r is keeper else "copy"}
        for c in conflicts:
            conflict_rows.append(dict(c, cluster=cid))

    # rung 4: same shape, nothing shared -- review only
    in_cluster = {i: ruf.find(i) for i in rel_by_id}
    shapes = []
    for r in releases:
        ds = [t.get("duration_seconds") for t in r["tracks"]]
        if len(ds) >= cfg["rung4_min_tracks"] and None not in ds:
            shapes.append((sum(ds), r["release_id"], ds))
    shapes.sort()
    r4 = UnionFind()
    r4_pairs = []
    tol = cfg["rung4_seconds"]
    for n, (sa, a, da) in enumerate(shapes):
        for sb, b, db in shapes[n + 1:]:
            if sb - sa > tol * len(da):
                break
            if len(da) != len(db) or in_cluster[a] == in_cluster[b]:
                continue
            gap = max(abs(x - y) for x, y in zip(da, db))
            if gap <= tol:
                lo, hi = sorted((a, b))
                r4_pairs.append({"a": lo, "b": hi,
                                 "max_gap_seconds": round(gap, 1)})
                r4.union(a, b)
    review = []
    for root, rids in sorted(r4.groups().items()):
        if len(rids) < 2:
            continue
        review.append({"id": short_id("len", rids), "rung": 4,
                       "releases": rids, "preselect": False,
                       "pairs": [p for p in r4_pairs if p["a"] in rids]})
    rel_at = {(r["volume_id"], r["path"]): r["release_id"] for r in releases}
    for c in title_clusters:
        if c.get("kind") != "same_title_review":
            continue
        rids = sorted({rel_at.get((v, p)) for v, p in
                       zip(c.get("volume_ids") or [], c.get("paths") or [])}
                      - {None})
        if len(rids) > 1:
            review.append({"id": short_id("title", rids), "rung": 5,
                           "releases": rids, "preselect": False,
                           "key": c.get("key")})

    return {
        "version": 1,
        "sources": sources,
        "rungs_available": [1, 2] + ([3] if F else []) + [4, 5],
        "thresholds": {k: cfg[k] for k in ("fingerprint_similarity",
                                           "rung3_seconds", "rung3_offset",
                                           "rung4_min_tracks",
                                           "rung4_seconds")},
        "quality_thresholds": thresholds,
        "quality_calibrated": False,
        "counts": {"recordings": len(recordings),
                   "release_clusters": len(clusters),
                   "review_clusters": len(review),
                   "duplicates": sum(len(c["duplicates"]) for c in clusters),
                   "conflicts": len(conflict_rows)},
        "recordings": recordings,
        "release_clusters": clusters,
        "review_clusters": review,
        "_conflict_rows": conflict_rows,
    }
