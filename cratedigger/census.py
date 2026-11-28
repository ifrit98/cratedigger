"""Census: every file on a volume, by kind -> census.jsonl

    python census.py --root E:\\ --out output/volumes/<id>/census.jsonl

Read-only. Files are listed, never changed; the only reads of file contents
are the optional --sniff, which reads the first 16 bytes of files whose
extension says nothing, to find audio hiding under the wrong name. Archives,
disc images and video are listed by kind and never opened.

One JSONL row per file: path (relative to the volume root, / separators),
size, mtime, ext, kind, and an error when the file could not be read.
Folders the walk could not list get a row with "dir": true and the error,
and OS folders such as $RECYCLE.BIN get one os_junk row each rather than
being walked, so every file on the drive is accounted for somewhere. A
recycle bin can hold music; its row says it was not walked.

A row carries "sniff" only when --sniff read it: the format found, or null.

Kinds: audio, sidecar, container, archive, video, image, playlist, os_junk,
app_data, other. app_data is the Music or iTunes app's own library: its
databases, the files inside a `.musiclibrary` bundle, and app preference
lists. Finder's translations of a folder's name (`.localized/*.strings`)
are os_junk. The summary (counts and bytes by kind and extension, unknown
extensions, unreadable files) is printed and saved beside the census as
census.summary.json. More than 0.1% unreadable means: image the drive
before going further.

This module is also the one place the file-kind and codec tables live;
scan.py, hashes.py and build.py take them from here.
"""
import argparse
import json
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import volumes

AUDIO_EXT = {".flac", ".mp3", ".dsf", ".dff", ".aif", ".aiff", ".aifc",
             ".wav", ".wv", ".ape", ".m4a", ".ogg", ".opus", ".alac",
             # added for consolidation: formats old drives hold
             ".wma", ".aac", ".mka", ".tta", ".shn", ".mpc", ".mp2", ".m4b",
             ".ac3", ".dts"}
SIDECAR_EXT = {".cue", ".log", ".txt", ".nfo", ".pdf", ".md5", ".sfv",
               ".accurip", ".ffp", ".st5", ".mht", ".rtf", ".sha1", ".sha256"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif",
             ".tiff"}
PLAYLIST_EXT = {".m3u", ".m3u8", ".pls", ".fpl", ".xspf", ".wpl"}
CONTAINER_EXT = {".iso", ".dmg"}
ARCHIVE_EXT = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz",
               ".lzh", ".cab", ".sit", ".sitx"}
VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg",
             ".mpeg", ".vob", ".m2ts", ".mts", ".ts", ".webm", ".flv",
             ".ogv"}

JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini", "ehthumbs.db",
              ".localized", "icon\r"}
JUNK_DIRS = {"System Volume Information", "$RECYCLE.BIN", "RECYCLER",
             ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
             ".DocumentRevisions-V100"}
JUNK_DIRS_LOWER = {d.lower() for d in JUNK_DIRS}
APP_EXT = {".musicdb", ".itdb", ".itl", ".itc", ".itc2", ".plist"}
APP_FILES = {"itunes library.xml", "itunes music library.xml"}
APP_BUNDLES = (".musiclibrary",)

# First bytes of audio formats, for files whose extension says nothing.
MAGIC = (
    (0, b"fLaC", "flac"),
    (0, b"ID3", "mp3"),
    (0, b"OggS", "ogg"),
    (0, b"DSD ", "dsf"),
    (0, b"FRM8", "dff"),
    (0, b"MAC ", "ape"),
    (0, b"wvpk", "wavpack"),
    (0, b"TTA1", "tta"),
    (0, b"MPCK", "musepack"),
    (0, b"MP+", "musepack"),
    (0, b"ajkg", "shorten"),
    (0, b"\x30\x26\xb2\x75\x8e\x66\xcf\x11", "asf"),
    (4, b"ftyp", "mp4"),
)
# Sniffed formats that are audio and nothing else. MP4 and ASF headers are
# shared with video, so those files stay in the census for review.
SNIFFED_AUDIO = {"flac", "mp3", "ogg", "dsf", "dff", "ape", "wavpack", "tta",
                 "musepack", "shorten", "wav", "aiff"}

# ffmpeg codec names. A codec on neither list is "unknown": not guessed.
LOSSY_CODECS = {"mp3", "mp2", "mp1", "aac", "vorbis", "opus",
                "wmav1", "wmav2", "wmapro", "musepack7", "musepack8",
                "ac3", "eac3"}
LOSSLESS_CODECS = {"flac", "alac", "wavpack", "ape", "tta", "shorten",
                   "wmalossless", "mlp", "truehd", "tak"}

UNREADABLE_WARN = 0.001

WORKERS = 2


def codec_family(codec):
    """'lossless', 'dsd', 'lossy' or 'unknown', from an ffmpeg codec name."""
    if not codec:
        return "unknown"
    if codec.startswith("dsd") or codec == "dst":
        return "dsd"
    if codec in LOSSY_CODECS:
        return "lossy"
    if codec in LOSSLESS_CODECS or codec.startswith("pcm_"):
        return "lossless"
    return "unknown"


def is_audio_row(row):
    """A census row the audio passes treat as audio."""
    if row.get("dir") or row.get("link"):
        return False
    return row.get("kind") == "audio" or (
        row.get("kind") == "other" and row.get("sniff") in SNIFFED_AUDIO)


def is_os_junk(name):
    n = name.lower()
    return name.startswith("._") or n in JUNK_FILES


def is_junk_dir(name):
    """Windows spells it $RECYCLE.BIN or $Recycle.Bin depending on age."""
    return name.lower() in JUNK_DIRS_LOWER


def ext_of(name):
    n = name.lower()
    if n.endswith(".iso.wv"):          # WavPack-compressed SACD image
        return ".iso.wv"
    return os.path.splitext(n)[1]


def kind_of(name, folders=()):
    """The kind of file NAME, in FOLDERS (its path's folder names)."""
    if is_os_junk(name):
        return "os_junk"
    ext = ext_of(name)
    if folders and folders[-1] == ".localized" and ext == ".strings":
        return "os_junk"
    if ext not in AUDIO_EXT and (
            ext in APP_EXT or name.lower() in APP_FILES
            or any(f.lower().endswith(APP_BUNDLES) for f in folders)):
        return "app_data"
    if ext == ".iso.wv" or ext in CONTAINER_EXT:
        return "container"
    for kind, exts in (("audio", AUDIO_EXT), ("sidecar", SIDECAR_EXT),
                       ("image", IMAGE_EXT), ("playlist", PLAYLIST_EXT),
                       ("archive", ARCHIVE_EXT), ("video", VIDEO_EXT)):
        if ext in exts:
            return kind
    return "other"


def sniff_bytes(head):
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    for offset, magic, name in MAGIC:
        if head[offset:offset + len(magic)] == magic:
            return name
    return None


def sniff(full):
    try:
        with open(full, "rb") as fh:
            return sniff_bytes(fh.read(16)), None
    except OSError as e:
        return None, "read: %s" % e


def walk(root, base):
    """Yield census rows for everything under `root`, paths relative to
    `base`. Never follows a symlink."""
    errors = []

    def onerror(e):
        errors.append(e)

    def rel(p):
        return os.path.relpath(p, base).replace("\\", "/")

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        while errors:
            e = errors.pop()
            yield {"path": rel(e.filename) if e.filename else rel(dirpath),
                   "dir": True, "kind": "other",
                   "error": "list: %s" % (e.strerror or e)}
        keep = []
        for d in sorted(dirnames):
            full = os.path.join(dirpath, d)
            if is_junk_dir(d):
                yield {"path": rel(full), "dir": True, "kind": "os_junk",
                       "walked": False}
            elif os.path.islink(full):
                yield {"path": rel(full), "dir": True, "kind": "other",
                       "link": True, "walked": False}
            else:
                keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            row = {"path": rel(full), "ext": ext_of(fn),
                   "kind": kind_of(fn, rel(dirpath).split("/"))}
            try:
                st = os.lstat(full)
                row["size"] = st.st_size
                row["mtime"] = int(st.st_mtime)
                if os.path.islink(full):
                    row["link"] = True
                    row["kind"] = "other"
            except OSError as e:
                row["error"] = "stat: %s" % (e.strerror or e)
            yield row
    while errors:
        e = errors.pop()
        yield {"path": rel(e.filename) if e.filename else "",
               "dir": True, "kind": "other",
               "error": "list: %s" % (e.strerror or e)}


def summarise(rows, volume_id, mount, root_rel):
    by_kind = defaultdict(lambda: {"files": 0, "bytes": 0})
    by_ext = defaultdict(lambda: {"files": 0, "bytes": 0, "kind": None})
    files = nbytes = unreadable = unreadable_dirs = 0
    unread_paths, sniffed = [], []
    for r in rows:
        if r.get("dir"):
            if r.get("error"):
                unreadable_dirs += 1
                unread_paths.append(r["path"])
            k = by_kind[r["kind"]]
            k.setdefault("folders", 0)
            k["folders"] += 1
            continue
        files += 1
        size = r.get("size") or 0
        nbytes += size
        by_kind[r["kind"]]["files"] += 1
        by_kind[r["kind"]]["bytes"] += size
        e = by_ext[r.get("ext") or "(none)"]
        e["files"] += 1
        e["bytes"] += size
        e["kind"] = r["kind"]
        if r.get("error"):
            unreadable += 1
            unread_paths.append(r["path"])
        if r.get("sniff"):
            sniffed.append({"path": r["path"], "sniff": r["sniff"]})
    share = (unreadable + unreadable_dirs) / float(files or 1)
    return {
        "volume_id": volume_id, "mount": mount, "root": root_rel,
        "created": int(time.time()), "files": files, "bytes": nbytes,
        "by_kind": dict(sorted(by_kind.items())),
        "by_ext": dict(sorted(by_ext.items())),
        "unknown_extensions": sorted(x for x, v in by_ext.items()
                                     if v["kind"] == "other"),
        "unreadable_files": unreadable,
        "unreadable_folders": unreadable_dirs,
        "unreadable_paths": unread_paths[:200],
        "unreadable_share": round(share, 6),
        "image_first": share > UNREADABLE_WARN,
        "audio_under_other_names": sniffed,
    }


def print_summary(s, out):
    print("census of %s (%s)" % (s["mount"], s["volume_id"]))
    print("  %d files, %.2f GB" % (s["files"], s["bytes"] / 1e9))
    for kind, v in s["by_kind"].items():
        extra = (", %d folders not walked" % v["folders"]
                 if v.get("folders") else "")
        print("  %-10s %7d files %10.2f GB%s"
              % (kind, v["files"], v["bytes"] / 1e9, extra))
    if s["unknown_extensions"]:
        print("  unknown extensions: %s"
              % ", ".join(s["unknown_extensions"][:30]))
    if s["audio_under_other_names"]:
        print("  audio under another extension: %d"
              % len(s["audio_under_other_names"]))
    print("  unreadable: %d files, %d folders"
          % (s["unreadable_files"], s["unreadable_folders"]))
    if s["image_first"]:
        print("\n!! more than %.1f%% of this drive could not be read. Image "
              "it first (for example\n   with ddrescue onto a scratch "
              "volume) and work from the image." % (UNREADABLE_WARN * 100))
    print("-> %s" % out)


def main():
    ap = argparse.ArgumentParser(
        description="List every file on a volume by kind (read-only).")
    ap.add_argument("--root", required=True,
                    help="the volume, or a folder on it, to list")
    ap.add_argument("--out", required=True, help="census.jsonl to write")
    ap.add_argument("--volume", default=None,
                    help="expected volume ID; refused if ROOT is on another")
    ap.add_argument("--sniff", action="store_true",
                    help="read 16 bytes of files with an unknown extension "
                         "to find mislabelled audio")
    ap.add_argument("--workers", type=int, default=WORKERS,
                    help="parallel reads for --sniff (old USB drives stall "
                         "under more)")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        sys.exit("cannot list %s: not found or not readable here (a "
                 "Mac-formatted drive is read on a Mac)" % root)
    out = os.path.abspath(args.out)
    info = volumes.open_volume(root, args.volume, out)
    vid, mount, root_rel = info["volume_id"], info["mount"], info["subroot"]

    base = volumes.long_path(os.path.realpath(mount))
    walk_root = volumes.long_path(os.path.realpath(info["root"]))
    t0 = time.time()
    rows = []
    for row in walk(walk_root, base):
        row["volume_id"] = vid
        rows.append(row)
        if len(rows) % 10000 == 0:
            print("  listed %d" % len(rows), flush=True)

    if args.sniff:
        todo = [r for r in rows if r["kind"] == "other" and not r.get("dir")
                and not r.get("link") and not r.get("error")]
        paths = [os.path.join(base, *r["path"].split("/")) for r in todo]
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            for r, (name, err) in zip(todo, pool.map(sniff, paths)):
                r["sniff"] = name        # present = read; None = no match
                if err:
                    r["error"] = err

    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    summary = summarise(rows, vid, mount, root_rel)
    summary["seconds"] = round(time.time() - t0, 1)
    summary["volume"] = {k: info.get(k) for k in (
        "label", "serial", "fs_type", "capacity_bytes", "remote", "marker",
        "source")}
    with open(summary_path(out), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    print_summary(summary, out)
    return 0


def summary_path(census_out):
    base = census_out[:-len(".jsonl")] if census_out.endswith(".jsonl") \
        else census_out
    return base + ".summary.json"


if __name__ == "__main__":
    sys.exit(main())
