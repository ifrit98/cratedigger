"""Phase 0: probe every audio file -> raw_probe.jsonl

Read-only. Never writes to the music tree.

Incremental by default: a file whose path, size and mtime are unchanged
since the last scan is reused from the previous probe rather than
re-read. ffprobe is the entire cost of this stage, so on a library that
has barely moved a rescan drops from minutes to seconds.

The reuse index lives beside the probe as `<out>.index.json`, not inside
the JSONL. Downstream loaders route unknown record kinds to "sidecar",
so a metadata record embedded in the probe would quietly corrupt
release provenance.

With --volume ID (consolidation) every path is relative to the volume's
root, not to --root, every record carries the volume ID, and the cache is
keyed on the volume and the scanned folder's place on it rather than on
where the drive happens to be mounted: a drive that comes back as F:
instead of E: is not probed again. The output may not be on the volume
being scanned. Without --volume the scan behaves exactly as before.
"""
import argparse
import json
import os
import subprocess
import time
import sys
from concurrent.futures import ThreadPoolExecutor

import census
import volumes

ROOT = os.getcwd()
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "raw_probe.jsonl")
WORKERS = 12
INDEX_VERSION = 2       # 2: volume-keyed caches; v1 caches rebuild once

# Paths in the probe are relative to BASE: ROOT itself, or with --volume the
# root of the volume ROOT is on.
BASE = ROOT
VOLUME = None

AUDIO_EXT = census.AUDIO_EXT
# Sniffed formats that are audio and nothing else. MP4 and ASF headers are
# shared with video, so those files stay in the census for review.
SNIFFED_AUDIO = {"flac", "mp3", "ogg", "dsf", "dff", "ape", "wavpack", "tta",
                 "musepack", "shorten", "wav", "aiff"}
CONTAINER_EXT = {".iso"}
SIDECAR_EXT = {".cue", ".log", ".txt", ".nfo", ".pdf", ".md5", ".sfv",
               ".accurip", ".jpg", ".jpeg", ".png", ".webp", ".m3u",
               ".m3u8", ".fpl", ".mht", ".rtf"}
SKIP_DIRS = {"System Volume Information", "$RECYCLE.BIN", "_library"}


def classify(fn):
    """'audio', 'container', 'sidecar', or None for files the scan ignores.

    OS junk is never probed: AppleDouble sidecars ("._Track.flac") a Mac
    leaves behind when copying onto a drive have the same extension as the
    real track beside them, so they would otherwise be probed as audio and
    only dropped by chance when ffprobe finds nothing playable in them.
    """
    if census.is_os_junk(fn):
        return None
    ext = os.path.splitext(fn)[1].lower()
    if ext in AUDIO_EXT:
        return "audio"
    if ext in CONTAINER_EXT:
        return "container"
    if ext in SIDECAR_EXT:
        return "sidecar"
    return None


def skipped_dir(name):
    return name in SKIP_DIRS or census.is_junk_dir(name)


def walk():
    """Yield (kind, abspath) for everything we care about."""
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if not skipped_dir(d)]
        for fn in filenames:
            kind = classify(fn)
            if kind:
                yield (kind, os.path.join(dirpath, fn))


def from_census(path, subroot):
    """(kind, abspath) for the census rows under SUBROOT, instead of walking.

    The census must be of this volume. Rows the census sniffed as audio are
    probed even when their extension says otherwise.
    """
    prefix = subroot + "/" if subroot else ""
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("volume_id") != VOLUME:
                sys.exit("refusing --from-census: %s lists volume %s, not %s"
                         % (path, r.get("volume_id"), VOLUME))
            path_rel = r.get("path", "")
            if r.get("dir") or r.get("error") or r.get("link"):
                continue
            if prefix and not path_rel.startswith(prefix):
                continue
            parts = path_rel.split("/")
            if any(skipped_dir(d) for d in parts[:-1]):
                continue
            kind = classify(parts[-1])
            if kind is None and r.get("sniff") in SNIFFED_AUDIO \
                    and not census.is_os_junk(parts[-1]):
                kind = "audio"
            if kind:
                yield (kind, os.path.join(BASE, *parts))


def rel(path):
    return os.path.relpath(path, BASE).replace("\\", "/")


def probe(path):
    """ffprobe one file. Returns a dict; never raises."""
    rec = {"path": rel(path)}
    if VOLUME:
        rec["volume_id"] = VOLUME
    try:
        rec["size"] = os.path.getsize(path)
        rec["mtime"] = int(os.path.getmtime(path))
    except OSError as e:
        rec["error"] = f"stat: {e}"
        return rec

    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", volumes.short_path(path)],
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        rec["error"] = "ffprobe timeout"
        return rec
    except Exception as e:  # noqa: BLE001 - want the scan to survive anything
        rec["error"] = f"ffprobe: {e}"
        return rec

    if proc.returncode != 0 or not proc.stdout.strip():
        rec["error"] = "ffprobe failed"
        return rec

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        rec["error"] = f"json: {e}"
        return rec

    fmt = data.get("format", {})
    rec["tags"] = fmt.get("tags", {})
    rec["duration"] = fmt.get("duration")
    rec["format_name"] = fmt.get("format_name")
    rec["bit_rate"] = fmt.get("bit_rate")

    # first audio stream only; cover-art streams are ignored
    for st in data.get("streams", []):
        if st.get("codec_type") != "audio":
            continue
        rec["codec"] = st.get("codec_name")
        rec["sample_rate"] = st.get("sample_rate")
        rec["channels"] = st.get("channels")
        rec["bits_per_raw_sample"] = st.get("bits_per_raw_sample")
        rec["bits_per_sample"] = st.get("bits_per_sample")
        rec["sample_fmt"] = st.get("sample_fmt")
        if not rec.get("duration"):
            rec["duration"] = st.get("duration")
        break
    rec["has_embedded_art"] = any(
        s.get("codec_type") == "video" for s in data.get("streams", [])
    )
    return rec


def index_path(out):
    return out + ".index.json"


def load_cache(out, root, retry_errors=False, volume=None, subroot=None):
    """Previous audio records keyed by path, when they are still valid.

    Returns {} whenever anything is off -- a different root, a version bump,
    a missing or unreadable file. Reuse has to be provably safe or not
    attempted. A volume scan is keyed on the volume ID and the scanned
    folder's path on it, so a new mount point keeps the cache; a legacy scan
    is keyed on its root, as before.
    """
    idx = index_path(out)
    if not (os.path.exists(out) and os.path.exists(idx)):
        return {}
    try:
        with open(idx, encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return {}
    if meta.get("version") != INDEX_VERSION:
        return {}
    if meta.get("volume_id") != volume:
        return {}
    if volume:
        if meta.get("subroot") != subroot:
            return {}
    elif os.path.normcase(os.path.abspath(meta.get("root", ""))) != \
            os.path.normcase(os.path.abspath(root)):
        return {}

    cache = {}
    try:
        with open(out, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") != "audio":
                    continue
                if r.get("error") and retry_errors:
                    continue
                if r.get("size") is None or r.get("mtime") is None:
                    continue
                if r.get("volume_id") != volume:
                    continue
                cache[r["path"]] = r
    except OSError:
        return {}
    return cache


def write_index(out, root, counts, volume=None, mount=None, subroot=None):
    meta = {"version": INDEX_VERSION,
            "root": os.path.abspath(root),
            "scanned": int(time.time()),
            "counts": counts}
    if volume:
        meta.update(volume_id=volume, mount=mount, subroot=subroot)
    try:
        with open(index_path(out), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=1)
    except OSError:
        pass


def open_volume(root, volume, out):
    """(mount, subroot) for a volume scan, or exit saying why not."""
    info = volumes.identify(root)
    vid = info.get("volume_id")
    if not vid:
        sys.exit("refusing: cannot identify the volume holding %s: %s"
                 % (root, info.get("error")))
    if vid != volume:
        sys.exit("refusing: %s is on %s, not %s" % (root, vid, volume))
    mount = info["mount"]
    subroot = volumes.relative_to(root, mount)
    if subroot is None:
        sys.exit("refusing: %s is not under its mount %s" % (root, mount))
    if volumes.inside(out, mount):
        sys.exit("refusing: %s is on the volume being scanned; a scan never "
                 "writes to a source volume" % out)
    return mount, subroot


def main():
    global ROOT, OUT, WORKERS, BASE, VOLUME
    ap = argparse.ArgumentParser(
        description="Probe every audio file under a root (read-only).")
    ap.add_argument("--root", default=ROOT, help="music directory to scan")
    ap.add_argument("--out", default=OUT, help="raw_probe.jsonl to write")
    ap.add_argument("--skip", action="append", default=[],
                    help="directory name to skip (repeatable)")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--full", action="store_true",
                    help="re-probe everything, ignoring the previous scan")
    ap.add_argument("--retry-errors", action="store_true",
                    help="re-probe files that failed last time")
    ap.add_argument("--volume", default=None, metavar="ID",
                    help="the volume ID ROOT is on (refused if it is on "
                         "another); paths become relative to the volume")
    ap.add_argument("--from-census", default=None, metavar="CENSUS",
                    help="take the file list from this volume's census "
                         "instead of walking again (needs --volume)")
    args = ap.parse_args()
    ROOT, OUT, WORKERS = args.root, args.out, args.workers
    SKIP_DIRS.update(args.skip)
    mount = subroot = None
    if args.from_census and not args.volume:
        sys.exit("--from-census needs --volume")
    if args.volume:
        mount, subroot = open_volume(os.path.abspath(ROOT), args.volume,
                                     os.path.abspath(OUT))
        VOLUME = args.volume
        BASE = volumes.long_path(os.path.realpath(mount))
        ROOT = volumes.long_path(os.path.realpath(ROOT))
        print("volume %s at %s%s" % (VOLUME, mount,
                                     ", folder " + subroot if subroot else ""),
              flush=True)
    else:
        BASE = ROOT

    out_dir = os.path.dirname(os.path.abspath(OUT))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    audio, containers, sidecars = [], [], []
    listing = (from_census(args.from_census, subroot) if args.from_census
               else walk())
    for kind, p in listing:
        (audio if kind == "audio" else
         containers if kind == "container" else sidecars).append(p)

    print(f"audio={len(audio)} containers={len(containers)} "
          f"sidecars={len(sidecars)}", flush=True)

    cache = {} if args.full else load_cache(OUT, ROOT, args.retry_errors,
                                            VOLUME, subroot)
    if cache:
        print(f"previous scan: {len(cache):,} usable records", flush=True)

    # Decide per file: reuse, or probe. A cached record is only trusted when
    # path, size and mtime all agree -- any of them moving means re-read.
    reuse, todo = [], []
    for p in audio:
        hit = cache.get(rel(p))
        if hit is not None:
            try:
                st = os.stat(p)
            except OSError:
                todo.append(p)
                continue
            if hit.get("size") == st.st_size and \
                    hit.get("mtime") == int(st.st_mtime):
                reuse.append(hit)
                continue
        todo.append(p)

    removed = len(cache) - len(reuse) if cache else 0
    if cache:
        print(f"  reusing {len(reuse):,}, probing {len(todo):,}"
              + (f", {removed:,} gone or changed" if removed > 0 else ""),
              flush=True)

    done = 0
    with open(OUT, "w", encoding="utf-8") as fh:
        for rec in reuse:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        if todo:
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                for rec in pool.map(probe, todo):
                    rec["kind"] = "audio"
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    done += 1
                    if done % 250 == 0:
                        print(f"  probed {done}/{len(todo)}", flush=True)

        containers_set = set(containers)
        for p in containers + sidecars:
            kind = "container" if p in containers_set else "sidecar"
            try:
                size = os.path.getsize(p)
            except OSError:
                size = None
            rec = {"kind": kind, "path": rel(p), "size": size}
            if VOLUME:
                rec["volume_id"] = VOLUME
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    errs = 0
    with open(OUT, encoding="utf-8") as fh:
        for line in fh:
            if '"error"' in line:
                errs += 1
    write_index(OUT, ROOT, {"audio": len(audio), "probed": done,
                            "reused": len(reuse), "errors": errs},
                VOLUME, mount, subroot)
    saved = ""
    if reuse:
        saved = f"  ({len(reuse):,} reused, ~{len(reuse)/750:.0f} min saved)"
    print(f"done. {done} probed, {errs} errors -> {OUT}{saved}")


if __name__ == "__main__":
    sys.exit(main())
