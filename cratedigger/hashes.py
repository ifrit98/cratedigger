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
  decode_errors    ffmpeg's error lines about the audio of a lossless or
                   DSD file
  lossy_decode_errors   the same for a lossy file: advisory, never damage
  picture_errors   ffmpeg's lines about an embedded cover picture (a bad
                   mimetype, a JPEG it cannot parse): the picture is not
                   the audio, so these are advisory, never damage
  checks           CHECKS, the version of these rules the row was made with

A truncated or bit-flipped FLAC can decode with exit status 0. Without
-err_detect crccheck a flipped byte in FLAC, WavPack or TTA decodes with no
error at all, so the frame CRCs are checked, and a FLAC is also checked
against its header's MD5. A truncated DSF can decode without error, and
ffprobe takes its length from the file size, so DSF truncation is not
detected.

Tags that are not part of the FLAC format: ffmpeg skips an ID3v2 tag in
front of fLaC by itself, and the header MD5 is read from behind it. An
ID3v1 tag at the end (the last 128 bytes, starting "TAG") is read by
ffmpeg as a broken frame, so such a FLAC is decoded from the bytes between
its tags, fed to  ffmpeg -f flac -i pipe:0 ; by hand, cut the tags off a
copy and run the command above on the copy.

Rows are appended and flushed as each file finishes, so a stopped run
resumes where it left off; a file whose size and mtime are unchanged is not
read again, unless it was called damaged, or its FLAC left unchecked for an
ID3 tag, under older rules (no "checks", or a lower one): those are read
again, since these rules may now clear them. At the end the file is
rewritten sorted by path, one row per file, so a resumed run ends
identical to one that was never interrupted.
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

import census
import rowstore
import volumes

INDEX_VERSION = 1
WORKERS = 2
CHUNK = 1 << 20
STOP_ENV = "CRATEDIGGER_TEST_HASH_STOP_AFTER"   # tests: die after N rows
MAX_ERROR_LINES = 10
# 2: picture errors are not damage; FLACs are checked behind ID3 tags
CHECKS = 2
# decoders ffmpeg runs on an embedded cover, never on the audio
PICTURE_CODECS = ("mjpeg", "png", "bmp", "gif", "tiff", "webp", "jpeg2000",
                  "jpegls")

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
        # "[flac @ 0x7f8e1c]" on macOS and Linux, "[flac @ 000001D2C3A4B5C0]"
        # on Windows
        ln = re.sub(r" @ (?:0x[0-9a-fA-F]+|[0-9a-fA-F]{8,})(?=\])", "",
                    ln).strip()
        for p in paths:
            if p:
                ln = ln.replace(p, rel)
        if ln:
            lines.append(ln)
    return lines


def split_errors(lines):
    """(audio lines, picture lines): lines about an embedded cover picture
    say nothing about the audio."""
    audio, picture = [], []
    for ln in lines:
        m = re.match(r"\[([^\]\s]+)\]", ln)
        if "attached picture" in ln.lower() or (
                m and m.group(1).lower() in PICTURE_CODECS):
            picture.append(ln)
        else:
            audio.append(ln)
    return audio, picture


def flac_span(head, tail, size):
    """(start, end) of the FLAC stream in a file of SIZE bytes, from its
    first 10 and last 128 bytes: behind an ID3v2 tag in front, before an
    ID3v1 tag at the end. (0, SIZE) when there is neither."""
    start, end = 0, size
    if len(head) >= 10 and head[:3] == b"ID3" and head[3] < 0xFF \
            and all(b < 0x80 for b in head[6:10]):
        n = 0
        for b in head[6:10]:
            n = n << 7 | b
        start = 10 + n + (10 if head[5] & 0x10 else 0)   # 0x10: a footer
    if len(tail) == 128 and tail[:3] == b"TAG" and size - 128 > start:
        end = size - 128
    return start, end


def stale(row):
    """True for a row older rules called damaged, or whose FLAC they left
    unchecked for an ID3 tag: these rules may clear it."""
    if not row or row.get("kind") != "audio" \
            or (row.get("checks") or 0) >= CHECKS:
        return False
    return bool(row.get("damaged")) or (row.get("flac_check") or "") \
        .startswith("not checked: an ID3 tag")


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


def feed(full, span, sink):
    """Copy bytes START:END of FULL (opened read-only) into SINK, then close
    it. ffmpeg may stop reading early; that is its error to report."""
    start, end = span
    try:
        with open(full, "rb") as fh:
            fh.seek(start)
            left = end - start
            while left > 0:
                block = fh.read(min(CHUNK, left))
                if not block:
                    break
                sink.write(block)
                left -= len(block)
    except (OSError, ValueError):
        pass
    finally:
        try:
            sink.close()
        except OSError:
            pass


def decode(full, size, native_bytes, span=None):
    """Decode the first audio stream to s32le: the whole file, or with
    SPAN only that byte range of a FLAC, fed through a pipe. Returns md5,
    decoded bytes, the native-depth MD5 (or None), stderr text, and an
    error or None."""
    source = ["-f", "flac", "-i", "pipe:0"] if span \
        else ["-i", volumes.short_path(full)]
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-err_detect", "crccheck"] \
        + source + ["-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "s32le", "-"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE,
                             stdin=subprocess.PIPE if span else None)
    except OSError as e:
        return None, 0, None, "", "ffmpeg: %s" % e
    err_chunks = []
    reader = threading.Thread(target=lambda: err_chunks.append(
        p.stderr.read()))
    reader.daemon = True
    reader.start()
    if span:
        writer = threading.Thread(target=feed, args=(full, span, p.stdin))
        writer.daemon = True
        writer.start()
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
    si = why_not = span = None
    if codec == "flac":
        try:
            with open(full, "rb") as fh:
                head = fh.read(10)
                if row["size"] >= 138:
                    fh.seek(row["size"] - 128)
                    tail = fh.read(128)
                else:
                    tail = b""
                start, end = flac_span(head, tail, row["size"])
                fh.seek(start)
                si, why_not = parse_streaminfo(fh.read(42))
            if why_not and start:
                why_not += " behind its ID3 tag"
            if end < row["size"] and si:
                span = (start, end)
        except OSError as e:
            why_not = "header unreadable: %s" % (e.strerror or e)
    native_bytes = None
    if si and si["md5"] and si["channels"] <= 2:
        native_bytes = native_slicer(si["bits"])

    md5, nbytes, native_md5, stderr, err = decode(full, row["size"],
                                                  native_bytes, span)
    errors, picture = split_errors(
        clean_errors(stderr, [full, volumes.short_path(full)], rel))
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
    if picture:
        row["picture_errors"] = picture[:MAX_ERROR_LINES]
    row["checks"] = CHECKS
    row["damaged"] = bool(damage)
    if damage:
        row["damage"] = damage
    return row


# ------------------------------------------------------- cache and output

index_path = rowstore.index_path


def load_rows(out, vid):
    return rowstore.load_rows(out, vid, INDEX_VERSION)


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
    return rowstore.read_by_path(
        path, lambda r: r.get("kind") == "audio" and not r.get("error"))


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
    todo, reused = [], 0
    for rel, kind in listing:
        full = os.path.join(base, *rel.split("/"))
        old = rows.get(rel)
        if rowstore.reusable(old, full, args.retry_errors) \
                and old.get("kind") == kind and not stale(old):
            reused += 1
            continue
        p = probe.get(rel)
        if p and not rowstore.reusable(p, full):
            p = None
        todo.append((full, rel, kind, vid, p))
    print("volume %s at %s: %d files, %d already hashed, %d to read "
          "(%.2f GB)" % (vid, info["mount"], len(listing), reused, len(todo),
                         rowstore.total_size(todo) / 1e9), flush=True)
    done = rowstore.run(out, vid, INDEX_VERSION, rows, todo, hash_file,
                        args.workers, STOP_ENV, {"all": bool(args.all)})

    # one row per file still in the census, sorted: rows an earlier --all
    # run made for non-audio files stay; rows for files now gone do not
    keep = {p: r for p, r in rows.items() if p in on_census}
    rowstore.compact(out, keep)

    current = [keep[rel] for rel, _k in listing if rel in keep]
    damaged = [r["path"] for r in current if r.get("damaged")]
    errors = [r["path"] for r in current if r.get("error")]
    meta = {"version": INDEX_VERSION, "volume_id": vid, "complete": True,
            "hashed": int(time.time()), "ffmpeg": ffmpeg_version(),
            "all": bool(args.all),
            "counts": {"files": len(listing), "reused": reused,
                       "read": done, "damaged": len(damaged),
                       "errors": len(errors)}}
    rowstore.write_index(out, meta)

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
