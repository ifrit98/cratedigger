"""Checksums: a file checksum and an audio checksum per file -> hashes.jsonl

    python hashes.py --root E:\\ --volume ID --census CENSUS --out OUT
                     [--probe RAW_PROBE] [--all] [--workers 2]

Read-only. Files are opened for reading and decoded by ffmpeg; nothing on
the volume is written, and the output may not be on it.

Every row: path (relative to the volume root), volume_id, kind, size,
mtime, sha256 (the whole file). Audio rows add:

  audio_md5        MD5 of the decoded audio as 32-bit little-endian PCM,
                   the value  ffmpeg -v error -err_detect crccheck -i FILE
                   -map 0:a:0 -c:a pcm_s32le -f md5 -  prints, so it can be
                   checked by hand. Retagging changes sha256, not this.
  audio_md5_exact  true for lossless and integer PCM codecs, whose decoding
                   is exact and compares across ffmpeg versions; false for
                   lossy, DSD and float PCM, which compare only within one
                   ffmpeg version
  ffmpeg           the ffmpeg version that decoded it
  codec, family    the codec and lossless / dsd / lossy / unknown
  decoded_samples  samples per channel that decoded
  flac_md5         a FLAC's own MD5 from its STREAMINFO header, or null
  flac_check       ok, or why it failed, or "not checked: <why>"
  damaged          true only on hard evidence: a FLAC whose audio does not
                   match its header's MD5 or sample count, a lossless file
                   that decoded with errors (CRC errors included) or came
                   up short, or a DSD file that decoded with errors.
                   false means no evidence was found, not that the file
                   was verified: WAV, AIFF, ALAC and lossy files carry no
                   checksum of their own to verify against
  damage           the reasons
  decode_errors    ffmpeg's error lines for a lossless or DSD file
  lossy_decode_errors   the same for a lossy file: advisory, never damage

A truncated or bit-flipped FLAC can decode with exit status 0. Without
-err_detect crccheck a flipped byte in FLAC, WavPack or TTA decodes with no
error at all, so the frame CRCs are checked, and a FLAC is also checked
against its header's MD5. A truncated DSF can decode without error, and
ffprobe takes its length from the file size, so DSF truncation is not
detected.

Rows are appended and flushed as each file finishes, so a stopped run
resumes where it left off; a file whose size and mtime are unchanged is not
read again. At the end the file is rewritten sorted by path, one row per
file, so a resumed run ends identical to one that was never interrupted.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import census
import volumes

INDEX_VERSION = 1
WORKERS = 2
CHUNK = 1 << 20
STOP_ENV = "CRATEDIGGER_TEST_HASH_STOP_AFTER"   # tests: die after N rows
MAX_ERROR_LINES = 10

_ffmpeg_version = None


# ------------------------------------------------------------ pure parts

def ffmpeg_version():
    global _ffmpeg_version
    if _ffmpeg_version is None:
        try:
            out = subprocess.run(["ffmpeg", "-version"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL).stdout
            m = re.search(rb"ffmpeg version (\S+)", out)
            _ffmpeg_version = m.group(1).decode("ascii", "replace") if m \
                else ""
        except OSError:
            _ffmpeg_version = ""
    return _ffmpeg_version or None


def parse_streaminfo(head):
    """A FLAC's STREAMINFO from its first 42 bytes, or (None, reason)."""
    if head[:3] == b"ID3":
        return None, "an ID3 tag comes before fLaC"
    if len(head) < 42 or head[:4] != b"fLaC":
        return None, "no fLaC header"
    if head[4] & 0x7F != 0 or int.from_bytes(head[5:8], "big") != 34:
        return None, "first block is not STREAMINFO"
    si = head[8:42]
    v = int.from_bytes(si[10:18], "big")
    md5 = si[18:34].hex()
    return {"sample_rate": v >> 44,
            "channels": ((v >> 41) & 7) + 1,
            "bits": ((v >> 36) & 31) + 1,
            "total_samples": v & ((1 << 36) - 1),
            "md5": None if md5 == "0" * 32 else md5}, None


# Depths at which the top bytes of ffmpeg's 32-bit samples were shown to
# reproduce a FLAC's own MD5. Others (8, 12, 20-bit) are "not checked":
# a depth not shown to work must not turn into a false "damaged".
VERIFIED_DEPTHS = (16, 24, 32)


def native_slicer(bits):
    """Bytes per sample a FLAC MD5 uses, or None when unverified."""
    if bits not in VERIFIED_DEPTHS:
        return None
    return bits // 8


def check_flac(si, why_not, decoded_samples, native_md5):
    """(flac_check, damage) for a decoded FLAC. Declines rather than guesses:
    anything it cannot verify is 'not checked', never damage."""
    if si is None:
        return "not checked: %s" % why_not, []
    damage = []
    if si["total_samples"] and decoded_samples is not None \
            and decoded_samples != si["total_samples"]:
        damage.append("decoded %d of the %d samples its header lists"
                      % (decoded_samples, si["total_samples"]))
    if si["md5"] is None:
        verdict = "not checked: its header holds no MD5"
    elif native_md5 is None:
        verdict = ("not checked: %d-bit, %d channels"
                   % (si["bits"], si["channels"]))
    elif native_md5 != si["md5"]:
        damage.append("its audio does not match the MD5 in its header")
        verdict = "mismatch"
    else:
        verdict = "ok"
    if damage and verdict == "ok":
        verdict = "short"
    return verdict, damage


def clean_errors(text, paths, rel):
    """ffmpeg's error lines without per-process addresses or mount paths,
    so a row does not change when the drive is mounted somewhere else."""
    lines = []
    for ln in text.splitlines():
        ln = re.sub(r" @ 0x[0-9a-fA-F]+", "", ln).strip()
        for p in paths:
            if p:
                ln = ln.replace(p, rel)
        if ln:
            lines.append(ln)
    return lines


# --------------------------------------------------------------- reading

def sha256_of(full):
    h = hashlib.sha256()
    with open(full, "rb") as fh:
        while True:
            block = fh.read(CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def probe_streams(full):
    """codec, channels, sample_rate, duration of the first audio stream."""
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", "-select_streams", "a:0",
             volumes.short_path(full)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120)
        data = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    st = (data.get("streams") or [{}])[0]
    return {"codec": st.get("codec_name"), "channels": st.get("channels"),
            "sample_rate": st.get("sample_rate"),
            "duration": (data.get("format") or {}).get("duration")
            or st.get("duration")}


def decode(full, size, native_bytes):
    """Decode the first audio stream to s32le. Returns md5, decoded bytes,
    the native-depth MD5 (or None), stderr text, and an error or None."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-err_detect", "crccheck",
           "-i", volumes.short_path(full),
           "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "s32le", "-"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
    except OSError as e:
        return None, 0, None, "", "ffmpeg: %s" % e
    err_chunks = []
    reader = threading.Thread(target=lambda: err_chunks.append(
        p.stderr.read()))
    reader.daemon = True
    reader.start()
    # a stalled old drive must not hang the run: at least 2 MB/s, or give up
    limit = 120 + size / 2e6
    timed_out = threading.Event()

    def stop():
        timed_out.set()
        p.kill()
    timer = threading.Timer(limit, stop)
    timer.start()
    md5, native, total, tail = hashlib.md5(), None, 0, b""
    if native_bytes:
        native = hashlib.md5()
    try:
        while True:
            block = p.stdout.read(CHUNK)
            if not block:
                break
            md5.update(block)
            total += len(block)
            if native is not None:
                data = tail + block
                cut = len(data) - len(data) % 4
                tail = data[cut:]
                data = data[:cut]
                nb = native_bytes
                out = bytearray(len(data) // 4 * nb)
                for i in range(nb):
                    out[i::nb] = data[4 - nb + i::4]
                native.update(bytes(out))
        p.wait()
    finally:
        timer.cancel()
        reader.join(5)
    stderr = b"".join(c for c in err_chunks if c).decode("utf-8", "replace")
    if timed_out.is_set():
        return None, total, None, stderr, (
            "decode stopped after %.0f s (the drive may be stalling)" % limit)
    if total == 0:
        return None, 0, None, stderr, ("ffmpeg decoded nothing (exit %s)"
                                       % p.returncode)
    return (md5.hexdigest(), total,
            native.hexdigest() if native is not None else None, stderr, None)


def hash_file(task):
    """One output row for one file. Never raises."""
    full, rel, kind, vid, probe = task
    row = {"path": rel, "volume_id": vid, "kind": kind}
    try:
        st = os.stat(full)
        row["size"], row["mtime"] = st.st_size, int(st.st_mtime)
        row["sha256"] = sha256_of(full)
    except OSError as e:
        row["error"] = "read: %s" % (e.strerror or e)
        return row
    if kind != "audio":
        return row

    info = probe or probe_streams(full)
    codec = info.get("codec")
    family = census.codec_family(codec)
    si = why_not = None
    if codec == "flac":
        try:
            with open(full, "rb") as fh:
                si, why_not = parse_streaminfo(fh.read(42))
        except OSError as e:
            why_not = "header unreadable: %s" % (e.strerror or e)
    native_bytes = None
    if si and si["md5"] and si["channels"] <= 2:
        native_bytes = native_slicer(si["bits"])

    md5, nbytes, native_md5, stderr, err = decode(full, row["size"],
                                                  native_bytes)
    errors = clean_errors(stderr, [full, volumes.short_path(full)], rel)
    channels = (si or {}).get("channels") or info.get("channels")
    try:
        channels = int(channels) if channels else None
    except ValueError:
        channels = None
    decoded = nbytes // (4 * channels) if channels else None
    row.update({"codec": codec, "family": family, "ffmpeg": ffmpeg_version(),
                "audio_md5": md5,
                "audio_md5_exact": family == "lossless"
                and not (codec or "").startswith("pcm_f"),
                "decoded_samples": decoded})
    if err:
        row["error"] = err
    damage = []
    if codec == "flac":
        row["flac_md5"] = (si or {}).get("md5")
        if err:
            # a decode that stalled or produced nothing proves nothing about
            # the file's length or MD5; its errors, if any, are below
            row["flac_check"] = "not checked: %s" % err
        else:
            row["flac_check"], damage = check_flac(si, why_not, decoded,
                                                   native_md5)
    elif family == "lossless" and decoded is not None and not err:
        try:
            expected = float(info.get("duration")) * int(info["sample_rate"])
        except (TypeError, ValueError, KeyError):
            expected = None
        if expected and decoded < expected * 0.99 - 4096:
            damage.append("decoded %d samples, about %d expected"
                          % (decoded, expected))
    if errors:
        if family in ("lossless", "dsd"):
            damage.append("decoded with errors")
            row["decode_errors"] = errors[:MAX_ERROR_LINES]
        else:
            row["lossy_decode_errors"] = errors[:MAX_ERROR_LINES]
    row["damaged"] = bool(damage)
    if damage:
        row["damage"] = damage
    return row


# ------------------------------------------------------- cache and output

def index_path(out):
    return out + ".index.json"


def load_rows(out, vid):
    """Rows from an earlier (possibly interrupted) run of this volume."""
    try:
        with open(index_path(out), encoding="utf-8") as fh:
            meta = json.load(fh)
        if meta.get("version") != INDEX_VERSION or \
                meta.get("volume_id") != vid:
            return {}
    except (OSError, ValueError):
        pass        # an interrupted run leaves no index; the rows decide
    rows = {}
    try:
        with open(out, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue            # the half-written last line of a crash
                if r.get("volume_id") != vid or not r.get("path"):
                    return {}
                rows[r["path"]] = r
    except OSError:
        return {}
    return rows


def reusable(row, full, retry_errors):
    if row is None or (row.get("error") and retry_errors):
        return False
    try:
        st = os.stat(full)
    except OSError:
        return False
    return row.get("size") == st.st_size and row.get("mtime") == \
        int(st.st_mtime)


def write_index(out, meta):
    tmp = index_path(out) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    os.replace(tmp, index_path(out))


def compact(out, rows):
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for path in sorted(rows):
            fh.write(json.dumps(rows[path], ensure_ascii=False,
                                sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, out)


def read_census(path, vid):
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("volume_id") != vid:
                sys.exit("refusing: %s is a census of %s, not %s"
                         % (path, r.get("volume_id"), vid))
            rows.append(r)
    return rows


def read_probe(path):
    """{path: stream info} from the volume's scan, when there is one."""
    out = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("kind") == "audio" and not r.get("error"):
                out[r["path"]] = r
    return out


def fmt_eta(seconds):
    if seconds is None:
        return "?"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return "%dh%02dm" % (h, m) if h else "%dm%02ds" % (m, s)


def main():
    ap = argparse.ArgumentParser(
        description="File and audio checksums for a volume (read-only).")
    ap.add_argument("--root", required=True, help="the volume's mount")
    ap.add_argument("--volume", required=True, help="its volume ID")
    ap.add_argument("--census", required=True, help="its census.jsonl")
    ap.add_argument("--out", required=True, help="hashes.jsonl to write")
    ap.add_argument("--probe", default=None,
                    help="its raw_probe.jsonl, to skip a header read per file")
    ap.add_argument("--all", action="store_true",
                    help="hash every file the census found, not only audio "
                         "(needed before a drive can be retired)")
    ap.add_argument("--workers", type=int, default=WORKERS,
                    help="parallel files (old USB drives stall under more)")
    ap.add_argument("--retry-errors", action="store_true",
                    help="read again the files that failed last time")
    args = ap.parse_args()

    out = os.path.abspath(args.out)
    info = volumes.open_volume(os.path.abspath(args.root), args.volume, out)
    vid = info["volume_id"]
    base = volumes.long_path(os.path.realpath(info["mount"]))
    if not ffmpeg_version():
        sys.exit("ffmpeg is needed for audio checksums and was not found")

    listing, on_census = [], set()
    for r in read_census(args.census, vid):
        if r.get("dir") or r.get("link") or r.get("error"):
            continue
        on_census.add(r["path"])
        if census.is_audio_row(r):
            listing.append((r["path"], "audio"))
        elif args.all:
            listing.append((r["path"], r.get("kind") or "other"))
    listing.sort()

    probe = read_probe(args.probe)
    rows = load_rows(out, vid)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    todo, reused = [], 0
    for rel, kind in listing:
        full = os.path.join(base, *rel.split("/"))
        old = rows.get(rel)
        if reusable(old, full, args.retry_errors) and old.get("kind") == kind:
            reused += 1
            continue
        p = probe.get(rel)
        if p and not reusable(p, full, False):
            p = None
        todo.append((full, rel, kind, vid, p))
    total_bytes = 0
    for t in todo:
        try:
            total_bytes += os.path.getsize(t[0])
        except OSError:
            pass
    print("volume %s at %s: %d files, %d already hashed, %d to read "
          "(%.2f GB)" % (vid, info["mount"], len(listing), reused, len(todo),
                         total_bytes / 1e9), flush=True)

    # until this run finishes, no earlier run's "complete" stands
    write_index(out, {"version": INDEX_VERSION, "volume_id": vid,
                      "complete": False, "all": bool(args.all)})
    # a crash can leave a half-written last line; start on a fresh one
    try:
        with open(out, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                ragged = fh.read(1) != b"\n"
            else:
                ragged = False
    except OSError:
        ragged = False
    stop_after = int(os.environ.get(STOP_ENV) or 0)
    done = done_bytes = 0
    t0 = last = time.time()
    with open(out, "a", encoding="utf-8") as fh:
        if ragged:
            fh.write("\n")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            for row in pool.map(hash_file, todo):
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True)
                         + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                rows[row["path"]] = row
                done += 1
                done_bytes += row.get("size") or 0
                if stop_after and done >= stop_after:
                    os._exit(3)          # a test standing in for a crash
                now = time.time()
                if now - last >= 10 or done == len(todo):
                    last = now
                    rate = done_bytes / max(now - t0, 1e-6)
                    eta = ((total_bytes - done_bytes) / rate) if rate else None
                    print("  %d/%d files, %.2f/%.2f GB, about %s left"
                          % (done, len(todo), done_bytes / 1e9,
                             total_bytes / 1e9, fmt_eta(eta)), flush=True)

    # one row per file still in the census, sorted: rows an earlier --all
    # run made for non-audio files stay; rows for files now gone do not
    keep = {p: r for p, r in rows.items() if p in on_census}
    compact(out, keep)

    current = [keep[rel] for rel, _k in listing if rel in keep]
    damaged = [r["path"] for r in current if r.get("damaged")]
    errors = [r["path"] for r in current if r.get("error")]
    meta = {"version": INDEX_VERSION, "volume_id": vid, "complete": True,
            "hashed": int(time.time()), "ffmpeg": ffmpeg_version(),
            "all": bool(args.all),
            "counts": {"files": len(listing), "reused": reused,
                       "read": done, "damaged": len(damaged),
                       "errors": len(errors)}}
    write_index(out, meta)

    print("done. %d read, %d reused, %d damaged, %d errors -> %s"
          % (done, reused, len(damaged), len(errors), out))
    for p in damaged[:20]:
        print("  damaged: %s" % p)
    if errors:
        print("\n!! %d files could not be read or decoded. If the drive is "
              "failing, image it\n   first (for example with ddrescue) and "
              "work from the image." % len(errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
