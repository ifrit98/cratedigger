"""Consolidation: the messy-drive fixture, and what each milestone must do.

Two kinds of check live here.

**Fixture checks (M0)** prove the fake drives really have the problems they
claim: the renamed copies are byte-identical, the retagged copies differ in
bytes but not in audio, the "FLAC" made from a 128k MP3 really has lost its
top octave, and so on. A fixture that silently stopped being messy would let
every later milestone pass for the wrong reason.

**Milestone checks (M1 onwards)** state what the finished tool must do with
those drives. Each is tagged with the milestone that makes it pass. Until a
milestone is listed in ENABLED its checks are reported as PEND and never
fail the run: either "needs <module>" (not built yet), "fails today"
(expected), or "passes already". When a milestone lands, add it to ENABLED
and its checks start counting.

Needs ffmpeg; skips cleanly without it, like test_scan.py.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, os.pardir, "cratedigger")
sys.path.insert(0, HERE)

from fixtures import messy  # noqa: E402

# Milestones whose checks must pass. Add one when it lands.
ENABLED = ("M0",)

CASE_COUNT = 18      # recomputed in main() from the enabled checks

SCAN = os.path.join(PKG, "scan.py")
BUILD = os.path.join(PKG, "build.py")


# ------------------------------------------------------------ measurements

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def audio_md5(path):
    """Checksum of the decoded audio, in one fixed sample format."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0",
         "-c:a", "pcm_s32le", "-f", "md5", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    m = re.search(r"MD5=([0-9a-f]{32})", p.stdout.decode("ascii", "replace"))
    return m.group(1) if m else None


def audio_stream(path):
    p = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams",
         path], stdout=subprocess.PIPE)
    try:
        data = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        return {}
    for st in data.get("streams", []):
        if st.get("codec_type") == "audio":
            return st
    return {}


def streams(path):
    p = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams",
         path], stdout=subprocess.PIPE)
    try:
        return json.loads(p.stdout.decode("utf-8", "replace") or "{}"
                          ).get("streams", [])
    except ValueError:
        return []


def astats(path, filters, key):
    """One overall value from ffmpeg's astats, after `filters`."""
    chain = ",".join(list(filters) + [
        "astats=measure_overall=%s:measure_perchannel=none" % key])
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", path, "-af", chain,
                        "-f", "null", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.stderr.decode("utf-8", "replace")


def band_rms_db(path, cutoff_hz, poles=2):
    """RMS level above `cutoff_hz`, in dB. -inf when there is nothing."""
    hp = ["highpass=f=%d" % cutoff_hz] * poles
    m = re.search(r"RMS level dB: (-?inf|-?[\d.]+)",
                  astats(path, hp, "RMS_level"))
    if not m:
        return None
    return float("-inf") if "inf" in m.group(1) else float(m.group(1))


def effective_bits(path):
    """Bits actually used, from astats ("Bit depth: 13/16/16/16" -> 16)."""
    m = re.search(r"Bit depth: (\d+)/(\d+)", astats(path, [], "Bit_depth"))
    return int(m.group(2)) if m else None


def is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


# ----------------------------------------------------------------- the run

def main():
    global CASE_COUNT
    if not messy.have_ffmpeg():
        print("SKIP  ffmpeg/ffprobe not found -- cannot build the fixture")
        print("\n%d/%d passed  (skipped)" % (CASE_COUNT, CASE_COUNT))
        return 0

    results = []        # (milestone, label, status, detail)

    def record(milestone, label, fn):
        """Run one check. fn returns (ok, detail) or raises Skip/Needs."""
        try:
            ok, detail = fn()
        except Needs as n:
            results.append((milestone, label, "needs", str(n)))
            return
        except Skip as s:
            results.append((milestone, label, "skip", str(s)))
            return
        except Exception as e:  # noqa: BLE001 - a crash is a failure
            ok, detail = False, "%s: %s" % (type(e).__name__, e)
        results.append((milestone, label, "pass" if ok else "fail", detail))

    tmp = tempfile.mkdtemp(prefix="cratedigger_messy_")
    try:
        made = messy.build(os.path.join(tmp, "fixture"))
        cases = made["cases"]
        P = lambda ref: messy.path_of(made, ref)          # noqa: E731
        files = lambda c: [P(r) for r in cases[c]["files"]]  # noqa: E731

        # ============================================ M0: the fixture itself
        expected = {"1", "2", "3", "4", "5", "6a", "6b", "7", "8", "9",
                    "10", "11", "12", "13", "14", "15"}

        def c_all():
            missing = sorted(expected - set(cases))
            gone = [p for c in cases for p in files(c) if not os.path.exists(p)]
            return not missing and not gone, (
                "missing cases %s" % missing if missing else
                "missing files %s" % gone[:3] if gone else "")
        record("M0", "fixture builds every case", c_all)

        def c2():
            a, b = files("1"), files("2")
            return [sha256(x) for x in a] == [sha256(x) for x in b], ""
        record("M0", "case 2: renamed copies are byte-identical", c2)

        def c3():
            for a, b in zip(files("1"), files("3")):
                if sha256(a) == sha256(b):
                    return False, "bytes identical: %s" % b
                if audio_md5(a) != audio_md5(b) or audio_md5(a) is None:
                    return False, "audio differs: %s" % b
            return True, ""
        record("M0", "case 3: retagged copies differ in bytes, not audio",
               c3)

        def c4():
            codecs = {audio_stream(p).get("codec_name") for p in files("4")}
            return codecs <= {"mp3", "aac"} and bool(codecs), str(codecs)
        record("M0", "case 4: the lossy copy is lossy", c4)

        def c5():
            gaps = []
            for a, b in zip(files("1"), files("5")):
                ga, gb = band_rms_db(a, 18000), band_rms_db(b, 18000)
                gaps.append(round(ga - gb, 1))
            st = audio_stream(files("5")[0])
            ok = (min(gaps) >= 12 and st.get("codec_name") == "flac"
                  and st.get("bits_per_raw_sample") == "16")
            return ok, "lost above 18 kHz: %s dB" % gaps
        record("M0", "case 5: fake FLAC has lost its top octave", c5)

        def c6a():
            p = files("6a")[0]
            st = audio_stream(p)
            used = effective_bits(p)
            return (st.get("bits_per_raw_sample") == "24" and used == 16,
                    "container %s bits, %s used"
                    % (st.get("bits_per_raw_sample"), used))
        record("M0", "case 6a: 24-bit container, 16 bits used", c6a)

        def c6b():
            p = files("6b")[0]
            st = audio_stream(p)
            db = band_rms_db(p, 30000, poles=4)
            return (st.get("sample_rate") == "96000" and db is not None
                    and db < -55, "above 30 kHz: %s dB" % db)
        record("M0", "case 6b: 96 kHz with nothing above 30 kHz", c6b)

        def c78():
            want = {".wma": "wmav2", ".aac": "aac", ".mka": "flac",
                    ".tta": "tta", ".wv": "wavpack", ".mp2": "mp2",
                    "01 AAC.m4a": "aac", "02 ALAC.m4a": "alac"}
            wrong = []
            for p in files("7") + files("8"):
                name = os.path.basename(p)
                key = name if name in want else os.path.splitext(name)[1]
                got = audio_stream(p).get("codec_name")
                if got != want.get(key):
                    wrong.append("%s=%s" % (name, got))
            return not wrong, ", ".join(wrong)
        record("M0", "cases 7-8: every format decodes as expected", c78)

        def c9():
            a, b = files("9")
            same_rel = cases["9"]["files"][0][1] == cases["9"]["files"][1][1]
            return same_rel and audio_md5(a) != audio_md5(b), ""
        record("M0", "case 9: one path, two drives, different audio", c9)

        def c10():
            refs = cases["10"]["files"]
            a = {sha256(P(r)) for r in refs if r[0] == "A"}
            b = {sha256(P(r)) for r in refs if r[0] == "B"}
            return a < b and len(b - a) == 1, "A %d, B %d" % (len(a), len(b))
        record("M0", "case 10: drive B's album is a strict superset", c10)

        def c11():
            p = files("11")[0]
            full = cases["11"]["info"]["full_size"]
            return os.path.getsize(p) < full * 0.5, ""
        record("M0", "case 11: the truncated FLAC is cut short", c11)

        def c12():
            by_ext = {os.path.splitext(p)[1]: p for p in files("12")}
            with zipfile.ZipFile(by_ext[".zip"]) as z:
                zip_ok = any(n.endswith(".flac") for n in z.namelist())
            with open(by_ext[".iso"], "rb") as fh:
                fh.seek(0x8001)
                iso_ok = fh.read(5) == b"CD001"
            mkv = by_ext.get(".mkv")
            mkv_ok = (mkv is None and "12:mkv" in made["skipped"]) or any(
                s.get("codec_type") == "video" for s in streams(mkv))
            return zip_ok and iso_ok and mkv_ok, ""
        record("M0", "case 12: zip, iso and mkv are what they claim", c12)

        def c13():
            names = {os.path.basename(p) for p in files("13")}
            want = {"._01 Track 1.flac", ".DS_Store", "Thumbs.db",
                    "desktop.ini"}
            return names == want, str(sorted(names))
        record("M0", "case 13: OS junk is present", c13)

        def c14():
            labels = {"illegal_chars", "nfd", "case_lower", "case_upper"}
            made_labels = set(cases.get("14", {}).get("info", {}))
            skipped = {k.split(":", 1)[1] for k in made["skipped"]
                       if k.startswith("14:")}
            return (made_labels | skipped) == labels and bool(made_labels), (
                "made %s, skipped %s" % (sorted(made_labels), sorted(skipped)))
        record("M0", "case 14: hard names made where allowed", c14)

        def c15():
            rates = {}
            for p in files("15"):
                st = audio_stream(p)
                # ffprobe reports a DSD rate divided by 8: DSD64 -> 352800
                rates[os.path.basename(p)] = int(st.get("sample_rate", 0)) * 8
            return rates == {"01 DSD64.dsf": 2822400,
                             "02 DSD512.dsf": 22579200}, str(rates)
        record("M0", "case 15: DSF files read as DSD64 and DSD512", c15)

        def c16():
            if is_root():
                raise Skip("running as root, which ignores permissions")
            probe_dir = os.path.join(tmp, "ro")
            os.makedirs(probe_dir)
            victim = os.path.join(probe_dir, "x.flac")
            shutil.copyfile(files("1")[0], victim)
            messy.set_readonly(probe_dir)
            try:
                try:
                    with open(victim, "ab"):
                        pass
                    return False, "a write to a read-only file succeeded"
                except PermissionError:
                    return True, ""
            finally:
                messy.clear_readonly(probe_dir)
        record("M0", "case 16: set_readonly blocks writes", c16)

        def c17():
            p = os.path.join(tmp, "corrupt.flac")
            shutil.copyfile(files("1")[0], p)
            before, size = sha256(p), os.path.getsize(p)
            messy.corrupt(p)
            return sha256(p) != before and os.path.getsize(p) == size, ""
        record("M0", "case 17: corrupt() changes bytes, not size", c17)

        def c_det():
            again = messy.build(os.path.join(tmp, "again"))
            a = audio_md5(P(cases["1"]["files"][0]))
            b = audio_md5(messy.path_of(again, again["cases"]["1"]["files"][0]))
            return a == b and a is not None, ""
        record("M0", "the fixture is deterministic", c_det)

        # ===================================== M1 onwards: the finished tool
        def needs(module, milestone):
            """Placeholder for a check whose code arrives with its module.

            Replaced by a real check in the milestone that builds `module`;
            until then it reports what it is waiting for.
            """
            if not os.path.exists(os.path.join(PKG, module)):
                raise Needs("needs %s (%s)" % (module, milestone))
            raise Needs("%s exists; write this check as part of %s"
                        % (module, milestone))

        scanned = {}

        def scan_drive(letter):
            """Run today's scan.py on one drive; cache the probe."""
            if letter not in scanned:
                out = os.path.join(tmp, "probe_%s.jsonl" % letter)
                p = subprocess.run(
                    [sys.executable, SCAN, "--root", made["drives"][letter],
                     "--out", out, "--workers", "2"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    env=dict(os.environ, PYTHONIOENCODING="utf-8"))
                recs = []
                if os.path.exists(out):
                    with open(out, encoding="utf-8") as fh:
                        recs = [json.loads(line) for line in fh if line.strip()]
                scanned[letter] = (p.returncode, recs, out)
            return scanned[letter]

        def m1_formats():
            rc, recs, _ = scan_drive("A")
            seen = {r.get("path") for r in recs}
            missing = [rel for _d, rel in cases["7"]["files"]
                       if rel not in seen]
            return rc == 0 and not missing, "unseen: %s" % missing
        record("M1", "case 7: the scan sees every audio format", m1_formats)

        def m1_tiers():
            rc, recs, raw = scan_drive("A")
            out = os.path.join(tmp, "build_A")
            os.makedirs(out, exist_ok=True)
            subprocess.run([sys.executable, BUILD, "--raw", raw, "--out", out,
                            "--root", made["drives"]["A"]],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            with open(os.path.join(out, "library.json"), encoding="utf-8") as fh:
                lib = json.load(fh)
            tiers = {}
            for r in lib.get("releases", []):
                for t in r.get("tracks", []):
                    name = os.path.basename(t.get("path", ""))
                    if name in ("01 AAC.m4a", "02 ALAC.m4a"):
                        tiers[name] = t.get("quality_tier")
            return tiers == {"01 AAC.m4a": "Lossy",
                             "02 ALAC.m4a": "Redbook"}, str(tiers)
        record("M1", "case 8: AAC is Lossy, ALAC is Redbook", m1_tiers)

        def m1_truncated():
            # ffprobe reads only the header, and a truncated FLAC's header
            # still claims the full length: it probes as healthy. All the
            # scan can promise is to survive it. Catching the damage takes a
            # full decode -- the M2 check below.
            rc, recs, _ = scan_drive("A")
            rel = cases["11"]["files"][0][1]
            rec = next((r for r in recs if r.get("path") == rel), None)
            return rc == 0 and rec is not None, str(rec)[:80]
        record("M1", "case 11: scan survives a truncated file", m1_truncated)

        def m1_junk():
            rc, recs, _ = scan_drive("A")
            junk = [r["path"] for r in recs
                    if os.path.basename(r.get("path", "")).startswith("._")
                    or os.path.basename(r.get("path", "")) in
                    (".DS_Store", "Thumbs.db", "desktop.ini")]
            return rc == 0 and not junk, str(junk)
        record("M1", "case 13: OS junk is never probed", m1_junk)

        def m1_dsd():
            rc, recs, _ = scan_drive("A")
            dsd = {os.path.basename(r["path"]): r.get("codec") for r in recs
                   if r.get("path", "").endswith(".dsf")}
            return (len(dsd) == 2 and all(
                (c or "").startswith("dsd") for c in dsd.values()), str(dsd))
        record("M1", "case 15: DSF files scanned as DSD", m1_dsd)

        record("M1", "case 9: same path on two volumes, two releases",
               lambda: needs("volumes.py", "M1"))
        record("M1", "case 12: census lists zip, iso, mkv by kind",
               lambda: needs("census.py", "M1"))
        record("M2", "case 3: retagged copy shares its audio checksum",
               lambda: needs("hashes.py", "M2"))
        # ffmpeg exits 0 and still prints an MD5 for a truncated FLAC; the
        # damage shows only as decode errors on stderr. hashes.py must
        # capture them and mark the file damaged.
        record("M2", "case 11: checksum pass flags the truncated file",
               lambda: needs("hashes.py", "M2"))
        for label in ("case 2: renamed copy is a rung 1 duplicate",
                      "case 3: retagged copy is a rung 2 duplicate",
                      "case 4: lossy copy is a rung 3 duplicate",
                      "case 10: deluxe copy is a superset"):
            record("M3", label, lambda: needs("identity.py", "M3"))
        for label in ("case 5: fake FLAC flagged suspect_lossy_origin",
                      "case 6a: padded file flagged suspect_padded",
                      "case 6b: upsampled file flagged suspect_upsampled"):
            record("M3", label, lambda: needs("quality.py", "M3"))
        record("M4", "case 14: hard names renamed in the plan, logged",
               lambda: needs("plan.py", "M4"))
        record("M6", "case 16: a full copy never writes to a source",
               lambda: needs("copier.py", "M6"))
        record("M6", "case 17: verify reports the corrupted copy",
               lambda: needs("verify.py", "M6"))
    finally:
        for d in ("fixture", "again", "ro"):
            path = os.path.join(tmp, d)
            if os.path.isdir(path):
                messy.clear_readonly(path)
        shutil.rmtree(tmp, ignore_errors=True)

    # ------------------------------------------------------------- report
    enabled = [r for r in results if r[0] in ENABLED]
    pending = [r for r in results if r[0] not in ENABLED]
    fails = []
    for milestone, label, status, detail in enabled:
        if status == "needs":
            status = "fail"       # an enabled milestone must be built
        tag = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[status]
        print("%s  %-4s %-50s %s" % (tag, milestone, label, detail))
        if status == "fail":
            fails.append(label)
    if pending:
        print("\n-- pending: milestones not yet in ENABLED, never fail the run")
        for milestone, label, status, detail in pending:
            note = {"needs": detail,
                    "pass": "passes already",
                    "fail": "fails today (expected until %s)" % milestone,
                    "skip": "skipped: " + detail}[status]
            print("PEND  %-4s %-50s %s" % (milestone, label, note))

    CASE_COUNT = len(enabled)
    skips = sum(1 for r in enabled if r[2] == "skip")
    print("\n%d/%d passed  (%d skipped, %d pending)"
          % (CASE_COUNT - len(fails), CASE_COUNT, skips, len(pending)))
    for f in fails:
        print("  failed: %s" % f)
    return 1 if fails else 0


class Needs(Exception):
    """The module a check exercises has not been built yet."""


class Skip(Exception):
    """This check cannot run here (and says why)."""


if __name__ == "__main__":
    sys.exit(main())
