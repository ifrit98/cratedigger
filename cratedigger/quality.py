"""Quality truth: is a lossless file what it claims to be? -> quality.jsonl

    python quality.py --root E:\\ --volume ID --probe RAW_PROBE --out OUT
                      [--hashes HASHES] [--workers 2] [--threshold NAME=DB]

Read-only. Lossless files only (a lossy file is already known to be lossy);
a file its checksum pass found damaged is listed, not measured.

Each file is measured whole when it lasts a minute or less, otherwise on
three 20-second windows at a quarter, half and three quarters of the way
in. One ffmpeg decode per window feeds:

  bits   effective bit depth: astats' Bit_depth, its second number, which
         counts down to the lowest bit any sample uses (its first number
         moves with loudness and is not used)
  all    RMS of the whole signal, to skip silent windows
  ref    RMS of 1-4 kHz, the reference band
  b14    14-16 kHz     b16  16-19 kHz     b19  19-21 kHz
  b24    24-48 kHz     b23  23-26 kHz     (only above 48 kHz)

Bands are cut with firequalizer, a steep FIR. Simple biquad filters leak a
recording's strong low end into the high bands and hide a cutoff. The
upsampling band starts at 24 kHz, clear of a resampler's transition band,
which spills past 22.05 kHz.

Flags. Each needs two measures to agree, in every window measured: a level
against the reference, and a cliff, the drop across the cutoff. A brick-wall
lowpass drops 20 to 50 dB there; music that just has little treble falls by
a few dB.

  suspect_lossy_origin  19-21 kHz at least 30 dB under 1-4 kHz, and 15 dB
                        under 14-16 kHz: the lowpass of a lossy encoder
  suspect_upsampled     above 48 kHz, but 24-48 kHz at least 20 dB under
                        1-4 kHz, and 19-21 kHz 10 dB over 23-26 kHz
  suspect_padded        effective bits at least 8 under the container's

The thresholds were set on synthetic white, pink and brown noise and are
provisional until calibrated on real recordings. Every measured value is
stored, and identity.py derives the flags again from the values with the
current thresholds, so changing a threshold needs no new measurement. A flag
only lowers a copy's rank where another copy exists; it never removes one.
"""
import argparse
import os
import re
import subprocess
import sys

import census
import hashes
import rowstore
import volumes

INDEX_VERSION = 1
WORKERS = 2
STOP_ENV = "CRATEDIGGER_TEST_QUALITY_STOP_AFTER"
WINDOW = 20.0
WHOLE_UP_TO = 60.0

DEFAULTS = {
    "lossy_band_db": -30.0,     # 19-21 kHz against 1-4 kHz, at most
    "lossy_cliff_db": 15.0,     # 14-16 kHz over 19-21 kHz, at least
    "upsampled_band_db": -20.0,  # 24-48 kHz against 1-4 kHz, at most
    "upsampled_cliff_db": 10.0,  # 19-21 kHz over 23-26 kHz, at least
    "padded_bits": 8,           # container bits over effective, at least
    "silent_db": -90.0,         # a window this quiet overall is skipped
}

BANDS_LOW = (("ref", 1000, 4000), ("b14", 14000, 16000),
             ("b16", 16000, 19000), ("b19", 19000, 21000))
BANDS_HIGH = (("b24", 24000, 48000), ("b23", 23000, 26000))
FLOOR = -200.0           # what a band with no energy at all is recorded as

STAT_RE = re.compile(r"\[astats@(\w+) @ [^\]]+\] (RMS level dB|Bit depth): "
                     r"(\S+)")


# ------------------------------------------------------------ pure parts

def windows(duration):
    """[(start, seconds or None)] to measure a file of DURATION seconds."""
    try:
        d = float(duration)
    except (TypeError, ValueError):
        return [(0.0, None)]
    if d <= WHOLE_UP_TO:
        return [(0.0, None)]
    return [(round(d * f - WINDOW / 2, 1), WINDOW) for f in (0.25, 0.5, 0.75)]


def bands_for(rate):
    high = rate and rate > 48000
    return BANDS_LOW + (BANDS_HIGH if high else ())


def accuracy_for(rate):
    """firequalizer's accuracy in Hz. Its FFT is about RATE / accuracy
    samples, and ffmpeg refuses one past 2^16 ("too small accuracy"), which
    2 Hz exceeds above 96 kHz. Bands are kHz wide, so 4 Hz loses nothing."""
    return max(2, -(-int(rate or 0) // 48000))


def graph(rate):
    """The -filter_complex for one window, and its output labels."""
    bands = bands_for(rate)
    acc = accuracy_for(rate)
    parts = ["[0:a:0]asplit=2[raw][m]",
             # the bit-depth branch must see the decoded samples: the band
             # filters want float, and lavfi would convert before asplit
             "[raw]astats@bits=measure_perchannel=none:"
             "measure_overall=Bit_depth+RMS_level[obits]",
             "[m]aresample,aformat=sample_fmts=fltp:channel_layouts=mono,"
             "asplit=%d%s" % (len(bands),
                              "".join("[i%s]" % b[0] for b in bands))]
    for name, lo, hi in bands:
        parts.append(
            "[i%s]firequalizer=gain='if(between(f\\,%d\\,%d)\\,0\\,-150)':"
            "delay=0.04:accuracy=%d:wfunc=nuttall,astats@%s="
            "measure_perchannel=none:measure_overall=RMS_level[o%s]"
            % (name, lo, hi, acc, name, name))
    return ";".join(parts), ["bits"] + [b[0] for b in bands]


def db(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        return FLOOR
    return FLOOR if v != v or v < FLOOR else round(v, 1)   # nan, -inf


def parse_stats(stderr):
    """{band: dB, 'all': dB, 'bits': int} from ffmpeg's astats output."""
    out = {}
    for name, what, value in STAT_RE.findall(stderr):
        if what == "Bit depth":
            parts = value.split("/")
            try:
                out["bits"] = int(parts[1] if len(parts) > 1 else parts[0])
            except ValueError:
                pass
        elif name == "bits":
            out["all"] = db(value)
        else:
            out[name] = db(value)
    return out


def flags_for(row, thresholds=None):
    """The flags a measured row earns under THRESHOLDS, and the evidence."""
    t = dict(DEFAULTS)
    t.update(thresholds or {})
    flags, why = [], {}
    wins = [w for w in row.get("windows") or [] if not w.get("silent")]
    if not wins:
        return flags, why
    rate = row.get("sample_rate") or 0
    if rate >= 44100 and all("b19" in w for w in wins):
        band = max(w["b19"] - w["ref"] for w in wins)
        cliff = min(w["b14"] - w["b19"] for w in wins)
        why["lossy_origin"] = {"band_db": round(band, 1),
                               "cliff_db": round(cliff, 1)}
        if band <= t["lossy_band_db"] and cliff >= t["lossy_cliff_db"]:
            flags.append("suspect_lossy_origin")
    if rate > 48000 and all("b24" in w for w in wins):
        band = max(w["b24"] - w["ref"] for w in wins)
        cliff = min(w["b19"] - w["b23"] for w in wins)
        why["upsampled"] = {"band_db": round(band, 1),
                            "cliff_db": round(cliff, 1)}
        if band <= t["upsampled_band_db"] \
                and cliff >= t["upsampled_cliff_db"]:
            flags.append("suspect_upsampled")
    bits = [w["bits"] for w in wins if w.get("bits")]
    container = row.get("container_bits")
    if bits and container:
        eff = max(bits)
        why["padded"] = {"container_bits": container, "effective_bits": eff}
        if container - eff >= t["padded_bits"]:
            flags.append("suspect_padded")
    return flags, why


# --------------------------------------------------------------- measuring

def measure_window(full, start, seconds, rate, silent_db):
    fc, labels = graph(rate)
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "info"]
    if start:
        cmd += ["-ss", "%.1f" % start]
    if seconds:
        cmd += ["-t", "%.1f" % seconds]
    cmd += ["-i", volumes.short_path(full), "-filter_complex", fc]
    for lab in labels:
        cmd += ["-map", "[o%s]" % lab, "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE,
                           timeout=300 + 10 * (seconds or 600))
    except subprocess.TimeoutExpired:
        return None, "measuring stopped after a timeout (the drive may be " \
                     "stalling)"
    except OSError as e:
        return None, "ffmpeg: %s" % e
    w = parse_stats(p.stderr.decode("utf-8", "replace"))
    if "ref" not in w or "all" not in w:
        return None, "ffmpeg measured nothing (exit %s)" % p.returncode
    w["start"] = start
    w["seconds"] = seconds
    w["silent"] = w["all"] <= silent_db
    return w, None


def measure_file(task):
    full, rel, vid, probe, thresholds = task
    row = {"path": rel, "volume_id": vid, "kind": "audio"}
    try:
        st = os.stat(full)
        row["size"], row["mtime"] = st.st_size, int(st.st_mtime)
    except OSError as e:
        row["error"] = "read: %s" % (e.strerror or e)
        return row
    bits = probe.get("bits_per_raw_sample") or probe.get("bits_per_sample")
    try:
        rate = int(probe.get("sample_rate") or 0)
    except ValueError:
        rate = 0
    try:
        bits = int(bits) or None
    except (TypeError, ValueError):
        bits = None
    row.update({"codec": probe.get("codec"), "sample_rate": rate or None,
                "container_bits": bits, "ffmpeg": hashes.ffmpeg_version()})
    wins = []
    for start, seconds in windows(probe.get("duration")):
        w, err = measure_window(full, start, seconds, rate,
                                thresholds["silent_db"])
        if err:
            row["error"] = err
            return row
        wins.append(w)
    row["windows"] = wins
    row["silent"] = all(w["silent"] for w in wins)
    row["flags"], row["evidence"] = flags_for(row, thresholds)
    return row


def main():
    ap = argparse.ArgumentParser(
        description="Measure whether lossless files are what they claim "
                    "(read-only).")
    ap.add_argument("--root", required=True, help="the volume's mount")
    ap.add_argument("--volume", required=True, help="its volume ID")
    ap.add_argument("--probe", required=True, help="its raw_probe.jsonl")
    ap.add_argument("--hashes", default=None,
                    help="its hashes.jsonl: damaged files are not measured")
    ap.add_argument("--out", required=True, help="quality.jsonl to write")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--threshold", action="append", default=[],
                    metavar="NAME=VALUE",
                    help="override a threshold: %s" % ", ".join(DEFAULTS))
    ap.add_argument("--retry-errors", action="store_true")
    args = ap.parse_args()

    thresholds = dict(DEFAULTS)
    for item in args.threshold:
        name, _, value = item.partition("=")
        if name not in DEFAULTS:
            sys.exit("unknown threshold %r; known: %s"
                     % (name, ", ".join(DEFAULTS)))
        thresholds[name] = float(value)

    out = os.path.abspath(args.out)
    info = volumes.open_volume(os.path.abspath(args.root), args.volume, out)
    vid = info["volume_id"]
    base = volumes.long_path(os.path.realpath(info["mount"]))
    if not hashes.ffmpeg_version():
        sys.exit("ffmpeg is needed to measure quality and was not found")

    probe = hashes.read_probe(args.probe)
    if probe and any(r.get("volume_id") != vid for r in probe.values()):
        sys.exit("refusing: %s is not a probe of %s" % (args.probe, vid))
    damaged = {}
    if args.hashes and os.path.exists(args.hashes):
        damaged = rowstore.read_by_path(args.hashes,
                                        lambda r: r.get("damaged"))
    else:
        print("no checksums for this drive yet: damaged files cannot be "
              "told apart and are measured too")

    rows = rowstore.load_rows(out, vid, INDEX_VERSION)
    todo, reused, listed = [], 0, set()
    for rel in sorted(probe):
        p = probe[rel]
        if census.codec_family(p.get("codec")) != "lossless":
            continue
        listed.add(rel)
        full = os.path.join(base, *rel.split("/"))
        old = rows.get(rel)
        if rel in damaged:
            # a damaged copy is never measured: its numbers would be noise
            if not (old and old.get("skipped") == "damaged"
                    and rowstore.reusable(old, full)):
                rows[rel] = {"path": rel, "volume_id": vid, "kind": "audio",
                             "size": damaged[rel].get("size"),
                             "mtime": damaged[rel].get("mtime"),
                             "skipped": "damaged"}
            reused += 1
            continue
        if rowstore.reusable(old, full, args.retry_errors) \
                and not old.get("skipped"):
            reused += 1
            continue
        if not rowstore.reusable(p, full):
            rows[rel] = {"path": rel, "volume_id": vid, "kind": "audio",
                         "error": "changed since it was scanned; run scan "
                                  "again"}
            continue
        todo.append((full, rel, vid, p, thresholds))

    print("volume %s at %s: %d lossless files, %d already measured, %d to "
          "measure (%.2f GB)" % (vid, info["mount"], len(listed), reused,
                                 len(todo), rowstore.total_size(todo) / 1e9),
          flush=True)
    done = rowstore.run(out, vid, INDEX_VERSION, rows, todo, measure_file,
                        args.workers, STOP_ENV)
    keep = {p: r for p, r in rows.items() if p in listed}
    rowstore.compact(out, keep)

    flagged = {}
    for r in keep.values():
        for f in r.get("flags") or []:
            flagged.setdefault(f, []).append(r["path"])
    errors = [p for p, r in keep.items() if r.get("error")]
    rowstore.write_index(out, {
        "version": INDEX_VERSION, "volume_id": vid, "complete": True,
        "ffmpeg": hashes.ffmpeg_version(), "thresholds": thresholds,
        "counts": {"files": len(listed), "measured": done, "reused": reused,
                   "errors": len(errors),
                   "flags": {f: len(v) for f, v in sorted(flagged.items())}}})
    print("done. %d measured, %d reused, %d errors -> %s"
          % (done, reused, len(errors), out))
    for f, paths in sorted(flagged.items()):
        print("  %s: %d" % (f, len(paths)))
        for p in paths[:10]:
            print("    %s" % p)
    print("flags are provisional until the thresholds are calibrated on real "
          "recordings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
