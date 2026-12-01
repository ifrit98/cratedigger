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
import csv
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, os.pardir, "cratedigger")
sys.path.insert(0, HERE)

from fixtures import messy  # noqa: E402

# Milestones whose checks must pass. Add one when it lands.
ENABLED = ("M0", "M1", "M2", "M3", "M4", "M6", "SF")

CASE_COUNT = 18      # recomputed in main() from the enabled checks

SCAN = os.path.join(PKG, "scan.py")
BUILD = os.path.join(PKG, "build.py")
CENSUS = os.path.join(PKG, "census.py")
HASHES = os.path.join(PKG, "hashes.py")
QUALITY = os.path.join(PKG, "quality.py")
FINGERPRINT = os.path.join(PKG, "fingerprint.py")
PLAN = os.path.join(PKG, "plan.py")
GUARD = os.path.join(PKG, "guard.py")
COPIER = os.path.join(PKG, "copier.py")
VERIFY = os.path.join(PKG, "verify.py")
RETIRE = os.path.join(PKG, "retire.py")
BUILD_PY = os.path.join(PKG, "build.py")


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


SECOND_LETTER_ENV = "CRATEDIGGER_TEST_SECOND_LETTER"


def subst_target(letter):
    """The folder a `subst` drive letter stands for, or None for any other
    kind of drive (a disk, a stick, a mapped share). Windows only."""
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.QueryDosDeviceW(letter, buf, 1024):
        return None
    t = buf.value
    return t[4:] if t.startswith("\\??\\") else None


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

        # Every M1 run sees the two fixture drives as volumes through the
        # test map, and writes its output to `work`, outside both drives.
        vid = {"A": "vol-test-A", "B": "vol-test-B"}
        drive = made["drives"]
        base_map = {drive[d]: vid[d] for d in "AB"}
        work = os.path.join(tmp, "work")
        os.makedirs(work)

        def run_py(script, args, mapping=None, cwd=None, env_extra=None):
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            env["CRATEDIGGER_VOLUME_MAP"] = json.dumps(
                base_map if mapping is None else mapping)
            env.update(env_extra or {})
            p = subprocess.run([sys.executable, script] + list(args),
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env=env, cwd=cwd)
            return p.returncode, p.stdout.decode("utf-8", "replace")

        def jsonl(path):
            if not os.path.exists(path):
                return []
            with open(path, encoding="utf-8") as fh:
                return [json.loads(line) for line in fh if line.strip()]

        scanned = {}

        def scan_drive(letter):
            """scan.py --volume on one drive; cached."""
            if letter not in scanned:
                out = os.path.join(work, "probe_%s.jsonl" % letter)
                rc, text = run_py(SCAN, ["--root", drive[letter],
                                         "--volume", vid[letter],
                                         "--out", out, "--workers", "2"])
                scanned[letter] = (rc, jsonl(out), out, text)
            return scanned[letter]

        censused = {}

        def census_drive(letter):
            if letter not in censused:
                out = os.path.join(work, "census_%s.jsonl" % letter)
                rc, text = run_py(CENSUS, ["--root", drive[letter],
                                           "--volume", vid[letter],
                                           "--out", out, "--sniff"])
                summary = {}
                sp = out[:-len(".jsonl")] + ".summary.json"
                if os.path.exists(sp):
                    with open(sp, encoding="utf-8") as fh:
                        summary = json.load(fh)
                censused[letter] = (rc, jsonl(out), summary, text)
            return censused[letter]

        built = {}

        def build(letters):
            key = "".join(letters)
            if key not in built:
                out = os.path.join(work, "build_" + key)
                args = []
                for letter in letters:
                    args += ["--raw", scan_drive(letter)[2]]
                rc, text = run_py(BUILD, args + ["--out", out])
                lib = {}
                if os.path.exists(os.path.join(out, "library.json")):
                    with open(os.path.join(out, "library.json"),
                              encoding="utf-8") as fh:
                        lib = json.load(fh)
                built[key] = (rc, lib, text)
            return built[key]

        def m1_tidy_album():
            rc, lib, text = build(["A"])
            folder = os.path.dirname(cases["1"]["files"][0][1])
            rs = [r for r in lib.get("releases", [])
                  if r.get("path") == folder]
            if rc or len(rs) != 1:
                return False, "rc %s, %d releases at %s" % (rc, len(rs),
                                                            folder)
            r = rs[0]
            tracks = r["tracks"]
            ok = (r["volume_id"] == vid["A"] and r["title"] == "Album One"
                  and len(tracks) == 3
                  and all(t["codec"] == "flac" and t["volume_id"] == vid["A"]
                          and t["quality_tier"] == "Redbook"
                          for t in tracks)
                  and [t["path"] for t in tracks]
                  == [ref[1] for ref in cases["1"]["files"]])
            return ok, "%s, %d tracks, %s" % (
                r["volume_id"], len(tracks),
                sorted({t["quality_tier"] for t in tracks}))
        record("M1", "case 1: the tidy album is a release on volume A",
               m1_tidy_album)

        def m1_formats():
            rc, recs, _, text = scan_drive("A")
            seen = {r.get("path") for r in recs}
            missing = [rel for _d, rel in cases["7"]["files"]
                       if rel not in seen]
            unmarked = [r["path"] for r in recs
                        if r.get("volume_id") != vid["A"]]
            return (rc == 0 and not missing and not unmarked,
                    "unseen: %s; no volume: %s; %s"
                    % (missing, unmarked[:2], text[-200:] if rc else ""))
        record("M1", "case 7: the scan sees every audio format", m1_formats)

        def m1_tiers():
            rc, lib, text = build(["A"])
            tiers = {}
            for r in lib.get("releases", []):
                for t in r.get("tracks", []):
                    name = os.path.basename(t.get("path", ""))
                    if name in ("01 AAC.m4a", "02 ALAC.m4a"):
                        tiers[name] = t.get("quality_tier")
            return tiers == {"01 AAC.m4a": "Lossy",
                             "02 ALAC.m4a": "Redbook"}, str(tiers)
        record("M1", "case 8: AAC is Lossy, ALAC is Redbook", m1_tiers)

        def m1_two_volumes():
            rc, lib, text = build(["A", "B"])
            folder = os.path.dirname(cases["9"]["files"][0][1])
            rs = [r for r in lib.get("releases", [])
                  if r.get("path") == folder]
            by_vol = {r.get("volume_id"): r for r in rs}
            if rc or len(rs) != 2 or set(by_vol) != set(vid.values()):
                return False, "rc %s, %d releases at %s: %s" % (
                    rc, len(rs), folder, sorted(by_vol))
            a, b = by_vol[vid["A"]], by_vol[vid["B"]]
            own = all(t.get("volume_id") == r["volume_id"]
                      and t.get("release_id") == r["release_id"]
                      for r in rs for t in r["tracks"])
            ok = (a["release_id"] != b["release_id"]
                  and a["tracks"][0]["track_id"] != b["tracks"][0]["track_id"]
                  and a["track_count"] == b["track_count"] == 1 and own
                  # the cover exists on drive B only
                  and b["has_cover_art"] and not a["has_cover_art"])
            return ok, "cover A=%s B=%s, tracks own=%s" % (
                a["has_cover_art"], b["has_cover_art"], own)
        record("M1", "case 9: same path on two volumes, two releases",
               m1_two_volumes)

        def m1_truncated():
            # ffprobe reads only the header, and a truncated FLAC's header
            # still claims the full length: it probes as healthy. All the
            # scan can promise is to survive it. Catching the damage takes a
            # full decode -- the M2 check below.
            rc, recs, _, _ = scan_drive("A")
            rel = cases["11"]["files"][0][1]
            rec = next((r for r in recs if r.get("path") == rel), None)
            return rc == 0 and rec is not None, str(rec)[:80]
        record("M1", "case 11: scan survives a truncated file", m1_truncated)

        def m1_census_kinds():
            rc, rows, summary, text = census_drive("A")
            by_path = {r["path"]: r for r in rows}
            want = {"zip": "archive", "iso": "container", "mkv": "video"}
            got, opened = {}, []
            for _d, rel in cases["12"]["files"]:
                r = by_path.get(rel, {})
                got[rel.rsplit(".", 1)[1]] = r.get("kind")
                if "sniff" in r:
                    opened.append(rel)
            if "12:mkv" in made["skipped"]:
                want.pop("mkv")
            lost = by_path.get(cases["12"]["info"]["mislabelled"], {})
            found = [x["path"] for x in summary.get(
                "audio_under_other_names", [])]
            return (rc == 0 and got == want and not opened
                    and lost.get("kind") == "other"
                    and lost.get("sniff") == "flac"
                    and found == [cases["12"]["info"]["mislabelled"]],
                    "%s; opened: %s; sniffed %s" % (got, opened, found))
        record("M1", "case 12: census lists zip, iso, mkv by kind",
               m1_census_kinds)

        def m1_junk():
            rc, recs, _, _ = scan_drive("A")
            probed = [r["path"] for r in recs
                      if os.path.basename(r.get("path", "")).startswith("._")
                      or os.path.basename(r.get("path", "")) in
                      (".DS_Store", "Thumbs.db", "desktop.ini")]
            crc, rows, _, _ = census_drive("A")
            kinds = {r["path"]: r["kind"] for r in rows}
            junk = {rel: kinds.get(rel) for _d, rel in cases["13"]["files"]}
            bin_dir = cases["13"]["info"]["junk_dir"]
            bin_row = [r for r in rows if r["path"] == bin_dir]
            in_bin = [r["path"] for r in recs + rows
                      if r["path"].startswith(bin_dir + "/")]
            ok = (rc == 0 and crc == 0 and not probed
                  and set(junk.values()) == {"os_junk"}
                  and len(bin_row) == 1 and bin_row[0].get("dir")
                  and bin_row[0]["kind"] == "os_junk"
                  and bin_row[0].get("walked") is False and not in_bin)
            return ok, "probed %s; bin %s; census %s" % (
                probed + in_bin, bin_row, junk)
        record("M1", "case 13: OS junk counted by census, never probed",
               m1_junk)

        def m1_dsd():
            rc, recs, _, _ = scan_drive("A")
            dsd = {os.path.basename(r["path"]): r.get("codec") for r in recs
                   if r.get("path", "").endswith(".dsf")}
            return (len(dsd) == 2 and all(
                (c or "").startswith("dsd") for c in dsd.values()), str(dsd))
        record("M1", "case 15: DSF files scanned as DSD", m1_dsd)

        def m1_census_complete():
            rc, rows, summary, _ = census_drive("A")
            bin_dir = cases["13"]["info"]["junk_dir"]
            on_disk = set()
            for dirpath, _dirs, names in os.walk(drive["A"]):
                for n in names:
                    rel = os.path.relpath(os.path.join(dirpath, n),
                                          drive["A"]).replace("\\", "/")
                    if not rel.startswith(bin_dir + "/"):
                        on_disk.add(rel)
            listed = {r["path"] for r in rows if not r.get("dir")}
            ok = (rc == 0 and listed == on_disk
                  and summary.get("files") == len(on_disk)
                  and summary.get("volume_id") == vid["A"]
                  and not summary.get("image_first"))
            return ok, "%d on disk, %d listed, missing %s" % (
                len(on_disk), len(listed), sorted(on_disk - listed)[:3])
        record("M1", "census accounts for every file on the drive",
               m1_census_complete)

        def m1_from_census():
            census_drive("A")
            out = os.path.join(work, "probe_A_from_census.jsonl")
            rc, text = run_py(SCAN, [
                "--root", drive["A"], "--volume", vid["A"], "--out", out,
                "--from-census", os.path.join(work, "census_A.jsonl")])
            walked = {r["path"] for r in scan_drive("A")[1]}
            listed = {r["path"]: r for r in jsonl(out)}
            lost = cases["12"]["info"]["mislabelled"]
            # the same files, plus the one only a sniff recognises as audio
            return (rc == 0 and walked and set(listed) == walked | {lost}
                    and listed[lost].get("codec") == "flac", (
                        "differ: %s" % sorted(walked ^ set(listed))[:3]))
        record("M1", "scan from the census matches a walking scan",
               m1_from_census)

        moved = os.path.join(tmp, "remount", "driveA moved")

        def remount_map():
            return {moved: vid["A"], drive["B"]: vid["B"]}

        def m1_remount():
            rc0, recs, out, _ = scan_drive("A")
            shutil.copytree(drive["A"], moved)       # copy2 keeps mtimes
            again = os.path.join(work, "probe_A_remount.jsonl")
            shutil.copyfile(out, again)
            shutil.copyfile(out + ".index.json", again + ".index.json")
            rc, text = run_py(SCAN, ["--root", moved, "--volume", vid["A"],
                                     "--out", again, "--workers", "2"],
                              remount_map())
            n = sum(1 for r in recs if r.get("kind") == "audio")
            same = (sorted(json.dumps(r, sort_keys=True) for r in recs)
                    == sorted(json.dumps(r, sort_keys=True)
                              for r in jsonl(again)))
            return (rc == 0 and ("reusing %d, probing 0" % n) in text
                    and same, text.strip().splitlines()[-1][:80])
        record("M1", "a volume mounted elsewhere re-probes nothing",
               m1_remount)

        def m1_subroot():
            rc0, recs, out, _ = scan_drive("A")
            again = os.path.join(work, "probe_A_sub.jsonl")
            shutil.copyfile(out, again)
            shutil.copyfile(out + ".index.json", again + ".index.json")
            rc, text = run_py(SCAN, ["--root", os.path.join(drive["A"], "DSD"),
                                     "--volume", vid["A"], "--out", again])
            paths = sorted(r["path"] for r in jsonl(again))
            return (rc == 0 and "previous scan" not in text
                    and paths == ["DSD/01 DSD64.dsf", "DSD/02 DSD512.dsf"],
                    str(paths))
        record("M1", "another folder on the volume keeps its own cache",
               m1_subroot)

        def m1_wrong_volume():
            out = os.path.join(work, "wrong.jsonl")
            rc, text = run_py(SCAN, ["--root", drive["B"], "--volume",
                                     vid["A"], "--out", out])
            return (rc != 0 and "refusing" in text
                    and not os.path.exists(out), text.strip()[-80:])
        record("M1", "scan refuses a root on another volume",
               m1_wrong_volume)

        def m1_out_on_source():
            bad = os.path.join(drive["A"], "out")
            rc1, t1 = run_py(SCAN, ["--root", drive["A"], "--volume",
                                    vid["A"], "--out",
                                    os.path.join(bad, "probe.jsonl")])
            rc2, t2 = run_py(CENSUS, ["--root", drive["A"], "--volume",
                                      vid["A"], "--out",
                                      os.path.join(bad, "census.jsonl")])
            return (rc1 != 0 and rc2 != 0 and not os.path.exists(bad),
                    (t1 + t2).strip()[-80:])
        record("M1", "census and scan refuse output on the source",
               m1_out_on_source)

        def m1_readonly():
            if is_root():
                raise Skip("running as root, which ignores permissions")
            if not os.path.isdir(moved):
                shutil.copytree(drive["A"], moved)
            messy.set_readonly(moved)
            try:
                rc1, t1 = run_py(CENSUS, [
                    "--root", moved, "--volume", vid["A"], "--out",
                    os.path.join(work, "ro_census.jsonl")], remount_map())
                rc2, t2 = run_py(SCAN, [
                    "--root", moved, "--volume", vid["A"], "--out",
                    os.path.join(work, "ro_probe.jsonl")], remount_map())
            finally:
                messy.clear_readonly(moved)
            return rc1 == 0 and rc2 == 0, (t1 + t2).strip()[-80:]
        record("M1", "census and scan finish on a read-only drive",
               m1_readonly)

        def m1_legacy_ids():
            # The pre-volume formula, written out here rather than imported,
            # so a change to build.py cannot move both sides at once.
            def old(prefix, path):
                return prefix + "_" + hashlib.sha1(
                    path.encode("utf-8")).hexdigest()[:12]
            raw = os.path.join(work, "legacy.jsonl")
            out = os.path.join(work, "build_legacy")
            rc1, _ = run_py(SCAN, ["--root", drive["A"], "--out", raw])
            rc2, text = run_py(BUILD, ["--raw", raw, "--out", out,
                                       "--root", drive["A"]])
            with open(os.path.join(out, "library.json"),
                      encoding="utf-8") as fh:
                lib = json.load(fh)
            bad = []
            for r in lib["releases"]:
                if r["release_id"] != old("rel", r["path"]) \
                        or r["volume_id"] != "legacy":
                    bad.append(r["path"])
                for t in r["tracks"]:
                    if t["track_id"] != old("trk", t["path"]):
                        bad.append(t["path"])
            ok = (rc1 == 0 and rc2 == 0 and not bad and lib["releases"]
                  and lib["schema"] == "faceted-music-library/2.0"
                  and [v["volume_id"] for v in lib["volumes"]] == ["legacy"])
            return ok, "moved: %s" % bad[:3]
        record("M1", "legacy IDs keep the pre-volume formula", m1_legacy_ids)

        def m1_merged_refused():
            # Each of these joins manifest paths to one --root: for a merged
            # manifest that names the wrong files, on source drives.
            build(["A", "B"])
            out = os.path.join(work, "build_AB")
            man = os.path.join(out, "library.json")
            runs = {
                "views": run_py(os.path.join(PKG, "views.py"),
                                ["--out", out, "--root", drive["A"]]),
                "browse": run_py(os.path.join(PKG, "general_app.py"), [
                    "--manifest", man, "--root", drive["A"], "--out",
                    os.path.join(work, "browser.html")]),
                "duplicates": run_py(os.path.join(PKG, "duplicates_app.py"), [
                    "--manifest", man, "--root", drive["A"], "--out",
                    os.path.join(work, "dupes.html")]),
            }
            wrong = [k for k, (rc, text) in runs.items()
                     if rc == 0 or "several volumes" not in text]
            made_files = [f for f in ("browser.html", "dupes.html")
                          if os.path.exists(os.path.join(work, f))]
            return (not wrong and not made_files
                    and not os.path.exists(os.path.join(out, "views")),
                    "did not refuse: %s %s" % (wrong, made_files))
        record("M1", "views, browser, duplicates refuse a merged manifest",
               m1_merged_refused)

        # ======================================== M2: checksums
        hashed = {}

        def hash_drive(letter, extra=(), out=None, mapping=None, root=None,
                       env_extra=None):
            census_drive(letter)
            if out is None:
                out = os.path.join(work, "hashes_%s.jsonl" % letter)
            args = ["--root", root or drive[letter], "--volume", vid[letter],
                    "--census", os.path.join(work, "census_%s.jsonl" % letter),
                    "--out", out] + list(extra)
            if letter in scanned or letter in "AB":
                args += ["--probe", scan_drive(letter)[2]]
            saved = {}
            for k, v in (env_extra or {}).items():
                saved[k] = os.environ.get(k)
                os.environ[k] = v
            try:
                rc, text = run_py(HASHES, args, mapping)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            return rc, {r["path"]: r for r in jsonl(out)}, out, text

        def hashes_of(letter):
            if letter not in hashed:
                hashed[letter] = hash_drive(letter)
            return hashed[letter]

        def m2_retagged():
            rc, rows, _, text = hashes_of("A")
            rcb, rowsb, _, _ = hashes_of("B")
            pairs = [(rows.get(a[1]), rowsb.get(b[1]))
                     for a, b in zip(cases["1"]["files"], cases["3"]["files"])]
            bad = [b["path"] if b else "?" for a, b in pairs
                   if not a or not b or a["sha256"] == b["sha256"]
                   or a["audio_md5"] != b["audio_md5"]
                   or not (a["audio_md5_exact"] and b["audio_md5_exact"])
                   or a["damaged"] or b["damaged"]]
            return rc == 0 and rcb == 0 and len(pairs) == 3 and not bad, (
                "wrong: %s %s" % (bad, text[-120:] if rc else ""))
        record("M2", "case 3: retagged copy shares its audio checksum",
               m2_retagged)

        def m2_truncated():
            # ffmpeg exits 0 and still prints an MD5 for a truncated FLAC;
            # the damage shows in its errors, its length and its header MD5.
            rc, rows, _, _ = hashes_of("A")
            r = rows.get(cases["11"]["files"][0][1], {})
            dmg = " ".join(r.get("damage", []))
            return (r.get("damaged") is True and r.get("flac_check")
                    == "mismatch" and "samples" in dmg
                    and r.get("decode_errors"), str(r.get("damage")))
        record("M2", "case 11: checksum pass flags the truncated file",
               m2_truncated)

        # drive C: made here, for files the shared fixture should not hold
        cdrive = os.path.join(tmp, "driveC")
        vid["C"] = "vol-test-C"
        drive["C"] = cdrive
        base_map[cdrive] = vid["C"]

        def make_drive_c():
            if os.path.isdir(cdrive):
                return
            os.makedirs(os.path.join(cdrive, "hires"))
            src = files("1")[0]
            flipped = os.path.join(cdrive, "flipped.flac")
            shutil.copyfile(src, flipped)
            messy.corrupt(flipped)
            with open(src, "rb") as fh:
                body = fh.read()
            id3v2 = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + b"\0" * 10
            with open(os.path.join(cdrive, "id3 first.flac"), "wb") as fh:
                fh.write(id3v2 + body)
            # an ID3v1 tag at the end, which ffmpeg reads as a broken frame
            id3v1 = b"TAG" + b"Invented Title".ljust(30, b"\0") + b"\0" * 95
            with open(os.path.join(cdrive, "id3 both ends.flac"), "wb") as fh:
                fh.write(id3v2 + body + id3v1)
            with open(flipped, "rb") as fh:
                bad = fh.read()
            with open(os.path.join(cdrive, "flipped tagged.flac"),
                      "wb") as fh:
                fh.write(id3v2 + bad + id3v1)
            # a cover picture whose mimetype length is impossible: ffmpeg
            # complains about the picture and decodes the audio fine
            pic = (3).to_bytes(4, "big") + (100).to_bytes(4, "big") \
                + b"\0" * 120
            with open(os.path.join(cdrive, "cover broken.flac"), "wb") as fh:
                fh.write(body[:42] + b"\x06" + len(pic).to_bytes(3, "big")
                         + pic + body[42:])
            shutil.copyfile(src, os.path.join(cdrive, "changing.flac"))
            for ext in (".wv", ".tta"):
                orig = P(next(r for r in cases["7"]["files"]
                              if r[1].endswith(ext)))
                dst = os.path.join(cdrive, "flipped" + ext)
                shutil.copyfile(orig, dst)
                messy.corrupt(dst)
            # lossy audio garbled in five places: ffmpeg complains, but a
            # lossy decoder's complaints are advisory, never damage
            aac = P(next(r for r in cases["7"]["files"]
                         if r[1].endswith(".aac")))
            with open(aac, "rb") as fh:
                body = bytearray(fh.read())
            rnd = random.Random(5)
            for k in range(5):
                o = len(body) // 6 * (k + 1)
                body[o:o + 64] = bytes(rnd.randrange(256) for _ in range(64))
            with open(os.path.join(cdrive, "garbled.aac"), "wb") as fh:
                fh.write(bytes(body))
            q = os.path.join(cdrive, "quality")
            os.makedirs(q)

            def brown(out, rate, amp=0.5, extra=()):
                messy.ff("-f", "lavfi", "-i", "anoisesrc=d=2:c=brown:r=%d:"
                         "a=%s:seed=31" % (rate, amp), "-ac", "2",
                         *(list(extra) + [out]))
            brown(os.path.join(q, "brown 16-44.flac"), 44100,
                  extra=["-sample_fmt", "s16"])
            brown(os.path.join(q, "brown 24-96.flac"), 96000,
                  extra=["-sample_fmt", "s32"])
            # about -50 dBFS: quiet, but every one of its 24 bits in use
            brown(os.path.join(q, "quiet 24-96.flac"), 96000, amp=0.003,
                  extra=["-sample_fmt", "s32"])
            # dark but genuine: far less treble than brown noise, falling
            # gently -- a level test alone would call these lossy/upsampled
            brown(os.path.join(q, "dark 16-44.flac"), 44100,
                  extra=["-af", "lowpass=f=1500:p=1", "-sample_fmt", "s16"])
            brown(os.path.join(q, "dark 24-96.flac"), 96000,
                  extra=["-af", "lowpass=f=1500:p=1", "-sample_fmt", "s32"])
            lossy = ["-c:a", "libmp3lame"] if "libmp3lame" in \
                messy.encoders() else ["-c:a", "aac"]
            low = os.path.join(tmp, "_brown128" + (
                ".mp3" if lossy[1] == "libmp3lame" else ".m4a"))
            messy.ff("-i", os.path.join(q, "brown 16-44.flac"),
                     *(lossy + ["-b:a", "128k", low]))
            messy.ff("-i", low, "-c:a", "flac", "-sample_fmt", "s16",
                     os.path.join(q, "fake from 128k.flac"))
            os.remove(low)
            messy.ff("-i", os.path.join(q, "brown 16-44.flac"), "-af",
                     "aresample=96000", "-c:a", "flac", "-sample_fmt", "s32",
                     os.path.join(q, "upsampled from 44.flac"))
            hi = os.path.join(cdrive, "hires")
            messy.noise(os.path.join(hi, "a.wav"), seed=200, rate=96000,
                        extra=["-c:a", "pcm_s24le"])
            messy.ff("-i", os.path.join(hi, "a.wav"), "-c:a", "wavpack",
                     "-bits_per_raw_sample", "24", os.path.join(hi, "a.wv"))
            messy.ff("-i", os.path.join(hi, "a.wav"), "-c:a", "flac",
                     os.path.join(hi, "a.flac"))

        def m2_flipped():
            make_drive_c()
            rc, rows, _, text = hash_drive("C")
            hashed["C"] = (rc, rows, None, text)
            f = rows.get("flipped.flac", {})
            i = rows.get("id3 first.flac", {})
            crc = [rows.get("flipped" + e, {}) for e in (".wv", ".tta")]
            original = hashes_of("A")[1].get(cases["1"]["files"][0][1], {})
            ok = (rc == 0
                  # caught twice: by the frame CRCs and the header MD5
                  and f.get("damaged") is True
                  and f.get("flac_check") == "mismatch"
                  and "CRC" in " ".join(f.get("decode_errors") or [])
                  # without crccheck these decode with no error at all
                  and all(c.get("damaged") is True and "CRC" in " ".join(
                      c.get("decode_errors") or []) for c in crc)
                  # an ID3 tag in front: checked behind it
                  and i.get("damaged") is False
                  and i.get("flac_check") == "ok"
                  and i.get("audio_md5") == original.get("audio_md5"))
            return ok, "flipped %s %s; wv/tta %s; id3 %s" % (
                f.get("flac_check"), f.get("damage"),
                [c.get("damaged") for c in crc], i.get("flac_check"))
        record("M2", "a flipped byte is caught by CRCs and the FLAC MD5",
               m2_flipped)

        def m2_tags_and_pictures():
            make_drive_c()
            rc, rows, _, _ = hashed.get("C") or hash_drive("C")
            original = hashes_of("A")[1].get(cases["1"]["files"][0][1], {})
            both = rows.get("id3 both ends.flac", {})
            cover = rows.get("cover broken.flac", {})
            bad = rows.get("flipped tagged.flac", {})
            ok = (both.get("damaged") is False
                  and both.get("flac_check") == "ok"
                  and not both.get("decode_errors")
                  and both.get("audio_md5") == original.get("audio_md5")
                  and cover.get("damaged") is False
                  and cover.get("flac_check") == "ok"
                  and not cover.get("decode_errors")
                  and "picture" in " ".join(cover.get("picture_errors")
                                            or [])
                  and cover.get("audio_md5") == original.get("audio_md5")
                  # the tags are cut off, the damage still shows
                  and bad.get("damaged") is True
                  and bad.get("flac_check") == "mismatch"
                  and "CRC" in " ".join(bad.get("decode_errors") or []))
            return ok, "both ends %s %s; cover %s %s %s; flipped %s %s" % (
                both.get("flac_check"), both.get("decode_errors"),
                cover.get("flac_check"), cover.get("decode_errors"),
                cover.get("picture_errors"), bad.get("flac_check"),
                bad.get("damage"))
        record("M2", "ID3 tags and a broken cover are not damage; real "
               "damage behind tags is", m2_tags_and_pictures)

        def m2_stale_reread():
            # rows the old rules got wrong are read again; others are not
            make_drive_c()
            rc, rows, _, _ = hashed.get("C") or hash_drive("C")
            out = os.path.join(work, "hashes_C.jsonl")
            old = dict(rows)
            old["id3 both ends.flac"] = dict(
                {k: v for k, v in rows["id3 both ends.flac"].items()
                 if k != "checks"}, damaged=True,
                damage=["decoded with errors"])
            old["id3 first.flac"] = dict(
                {k: v for k, v in rows["id3 first.flac"].items()
                 if k != "checks"},
                flac_check="not checked: an ID3 tag comes before fLaC")
            with open(out, "w", encoding="utf-8") as fh:
                for p in sorted(old):
                    fh.write(json.dumps(old[p]) + "\n")
            rc2, rows2, _, text = hash_drive("C")
            hashed["C"] = (rc2, rows2, out, text)
            return (rc2 == 0 and ", 2 to read" in text
                    and rows2["id3 both ends.flac"].get("damaged") is False
                    and rows2["id3 first.flac"].get("flac_check") == "ok"
                    and rows2["flipped.flac"].get("damaged") is True,
                    text.strip().splitlines()[0][-50:])
        record("M2", "rows older rules called damaged are read again",
               m2_stale_reread)

        def m2_hires_equal():
            make_drive_c()
            rc, rows, _, _ = hashed.get("C") or hash_drive("C")
            got, depth = {}, {}
            for ext in ("wav", "wv", "flac"):
                st = audio_stream(os.path.join(cdrive, "hires", "a." + ext))
                bits = st.get("bits_per_raw_sample") or ""
                if ext == "wav":
                    bits = str(st.get("bits_per_sample"))
                depth[ext] = (bits, st.get("sample_rate"))
                r = rows.get("hires/a." + ext, {})
                got[ext] = (r.get("audio_md5"), r.get("audio_md5_exact"))
            md5s = {v[0] for v in got.values()}
            return (set(depth.values()) == {("24", "96000")}
                    and len(md5s) == 1 and None not in md5s
                    and all(v[1] for v in got.values()),
                    "depth %s, %d distinct checksums" % (depth, len(md5s)))
        record("M2", "WAV, WavPack, FLAC of one 24/96 source match",
               m2_hires_equal)

        def m2_lossy_advisory():
            make_drive_c()
            rc, rows, _, _ = hashed.get("C") or hash_drive("C")
            g = rows.get("garbled.aac", {})
            return (g.get("family") == "lossy" and g.get("lossy_decode_errors")
                    and g.get("damaged") is False
                    and "decode_errors" not in g,
                    "%s errors, damaged %s" % (
                        len(g.get("lossy_decode_errors") or []),
                        g.get("damaged")))
        record("M2", "lossy decode errors are recorded, never damage",
               m2_lossy_advisory)

        def m2_changed():
            # runs after every other drive C check: it changes the drive
            make_drive_c()
            if "C" not in hashed:
                hashed["C"] = hash_drive("C")
            before = hashed["C"][1].get("changing.flac", {})
            p = os.path.join(cdrive, "changing.flac")
            messy.corrupt(p)
            st = os.stat(p)
            os.utime(p, (st.st_atime, st.st_mtime + 5))
            rc, rows, _, text = hash_drive("C")
            after = rows.get("changing.flac", {})
            return (rc == 0 and ", 1 to read" in text
                    and after.get("sha256") != before.get("sha256")
                    and after.get("damaged") is True,
                    text.strip().splitlines()[0][-50:])
        record("M2", "a file changed since the last run is read again",
               m2_changed)

        def m2_no_false_damage():
            sys.path.insert(0, PKG)
            import hashes as H
            truncated = cases["11"]["files"][0][1]
            wrong, n = [], 0
            for letter in "AB":
                rc, rows, _, _ = hashes_of(letter)
                for path, r in rows.items():
                    if r.get("kind") != "audio":
                        continue
                    n += 1
                    fam = r.get("family")
                    want_exact = fam == "lossless"
                    if (r.get("damaged") != (path == truncated
                                             and letter == "A")
                            or r.get("audio_md5_exact") != want_exact
                            or r.get("ffmpeg") != H.ffmpeg_version()
                            or not r.get("audio_md5")
                            or fam == "unknown"):
                        wrong.append("%s:%s" % (letter, path))
            return n > 30 and not wrong, "%d audio files; wrong: %s" % (
                n, wrong[:3])
        record("M2", "no intact file is called damaged", m2_no_false_damage)

        def m2_documented_md5():
            rc, rows, _, _ = hashes_of("A")
            picks = [files("1")[0]] + [P(r) for r in cases["15"]["files"]] + [
                P(r) for r in cases["7"]["files"][:2]]
            def documented(p):       # as printed in docs/consolidate.md
                out = subprocess.run(
                    ["ffmpeg", "-v", "error", "-err_detect", "crccheck",
                     "-i", p, "-map", "0:a:0", "-c:a", "pcm_s32le", "-f",
                     "md5", "-"], stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE).stdout.decode("ascii", "replace")
                m = re.search(r"MD5=([0-9a-f]{32})", out)
                return m.group(1) if m else None
            bad = [p for p in picks
                   if rows.get(os.path.relpath(p, drive["A"]).replace(
                       "\\", "/"), {}).get("audio_md5") != documented(p)]
            return not bad and len(picks) >= 4, "differs: %s" % bad
        record("M2", "audio_md5 is what the documented command prints",
               m2_documented_md5)

        def m2_resume():
            rc0, rows0, full, _ = hashes_of("A")
            part = os.path.join(work, "hashes_A_resumed.jsonl")
            rc1, _, _, _ = hash_drive("A", out=part, env_extra={
                "CRATEDIGGER_TEST_HASH_STOP_AFTER": "5"})
            with open(part, encoding="utf-8") as fh:
                lines = [ln for ln in fh if ln.strip()]
            with open(part + ".index.json", encoding="utf-8") as fh:
                stopped_complete = json.load(fh).get("complete")
            with open(part, "a", encoding="utf-8") as fh:
                fh.write('{"path": "Music/half-writ')    # a crash mid-line
            rc2, _, _, text = hash_drive("A", out=part)
            with open(full, "rb") as a, open(part, "rb") as b:
                want, got = a.read(), b.read()
            same = want == got
            first = next(((x, y) for x, y in zip(want.splitlines(),
                                                 got.splitlines()) if x != y),
                         None)
            with open(part + ".index.json", encoding="utf-8") as fh:
                resumed_complete = json.load(fh).get("complete")
            return (rc1 == 3 and len(lines) == 5 and rc2 == 0
                    and stopped_complete is False and resumed_complete is True
                    and "5 already hashed" in text and same,
                    "stopped rc %s with %d rows (complete %s); resumed rc %s; "
                    "identical %s%s" % (
                        rc1, len(lines), stopped_complete, rc2, same,
                        "; first difference %r / %r" % (
                            first[0][:160], first[1][:160]) if first else ""))
        record("M2", "an interrupted run resumes to the same result",
               m2_resume)

        def m2_remount():
            rc0, rows0, full, _ = hashes_of("A")
            if not os.path.isdir(moved):
                shutil.copytree(drive["A"], moved)
            again = os.path.join(work, "hashes_A_moved.jsonl")
            shutil.copyfile(full, again)
            shutil.copyfile(full + ".index.json", again + ".index.json")
            rc, rows, _, text = hash_drive("A", out=again, root=moved,
                                           mapping=remount_map())
            with open(full, "rb") as a, open(again, "rb") as b:
                same = a.read() == b.read()
            return (rc == 0 and ", 0 to read" in text and same,
                    text.strip().splitlines()[0][-60:])
        record("M2", "a volume mounted elsewhere re-reads nothing",
               m2_remount)

        def m2_all():
            rc0, audio_rows, _, _ = hashes_of("A")
            rc, rows, _, _ = hash_drive("A", extra=["--all"], out=os.path.join(
                work, "hashes_A_all.jsonl"))
            _, crows, _, _ = census_drive("A")
            listed = {r["path"] for r in crows if not r.get("dir")}
            other = [r for r in rows.values() if r["kind"] != "audio"]
            ok = (rc == 0 and set(rows) == listed
                  and set(audio_rows) < set(rows)
                  and all(r.get("sha256") and "audio_md5" not in r
                          for r in other)
                  and {"archive", "container", "os_junk"}
                  <= {r["kind"] for r in other}
                  and all(r["kind"] == "audio" for r in audio_rows.values()))
            return ok, "%d of %d files, %d non-audio" % (
                len(rows), len(listed), len(other))
        record("M2", "--all hashes every census file, audio only by default",
               m2_all)

        def m2_refusals():
            bad = os.path.join(drive["A"], "out")
            census_drive("A")
            rc1, _, _, t1 = hash_drive("A", out=os.path.join(bad, "h.jsonl"))
            if is_root():
                return rc1 != 0 and not os.path.exists(bad), t1[-60:]
            if not os.path.isdir(moved):
                shutil.copytree(drive["A"], moved)
            messy.set_readonly(moved)
            try:
                rc2, rows, _, t2 = hash_drive(
                    "A", out=os.path.join(work, "ro_hashes.jsonl"),
                    root=moved, mapping=remount_map())
            finally:
                messy.clear_readonly(moved)
            return (rc1 != 0 and not os.path.exists(bad) and rc2 == 0
                    and rows, (t1 + t2).strip()[-80:])
        record("M2", "hash refuses output on the source; reads read-only",
               m2_refusals)

        def m2_declines():
            sys.path.insert(0, PKG)
            import hashes as H
            si = {"sample_rate": 44100, "channels": 2, "bits": 20,
                  "total_samples": 100, "md5": "ab" * 16}
            v20, d20 = H.check_flac(si, None, 100, None)
            v0, d0 = H.check_flac(dict(si, bits=16, md5=None), None, 100,
                                  "cd" * 16)
            vn, dn = H.check_flac(None, "an ID3 tag comes before fLaC",
                                  100, None)
            vs, ds = H.check_flac(dict(si, bits=16), None, 40, "ab" * 16)
            cleaned = H.clean_errors(
                "[flac @ 0x7f8e1c] invalid residual in /Volumes/E/x.flac\n",
                ["/Volumes/E/x.flac"], "x.flac")
            cleaned_nt = H.clean_errors(
                "[flac @ 000001d2c3a4b5c0] invalid residual in E:\\x.flac\n",
                ["E:\\x.flac"], "x.flac")
            ok = (H.native_slicer(20) is None and H.native_slicer(8) is None
                  and H.native_slicer(24) == 3
                  and v20.startswith("not checked") and not d20
                  and v0.startswith("not checked") and not d0
                  and vn.startswith("not checked") and not dn
                  and vs == "short" and ds
                  and H.parse_streaminfo(b"ID3\x04" + b"\0" * 40)[0] is None
                  and cleaned == ["[flac] invalid residual in x.flac"]
                  and cleaned_nt == cleaned
                  # cover-picture lines are set apart from audio lines
                  and H.split_errors([
                      "[mjpeg] unable to decode APP fields: Invalid data",
                      "[flac] Could not read mimetype from an attached "
                      "picture.", "[flac] invalid sync code"]) == (
                      ["[flac] invalid sync code"],
                      ["[mjpeg] unable to decode APP fields: Invalid data",
                       "[flac] Could not read mimetype from an attached "
                       "picture."])
                  # ID3v2 size is synchsafe; 0x10 adds a 10-byte footer
                  and H.flac_span(b"ID3\x04\x00\x00\x00\x00\x01\x00",
                                  b"x" * 128, 1000) == (138, 1000)
                  and H.flac_span(b"ID3\x04\x00\x10\x00\x00\x00\x0a",
                                  b"TAG" + b"\0" * 125, 1000) == (30, 872)
                  and H.flac_span(b"fLaC\0\0\0\x22\0\0",
                                  b"\0" * 128, 1000) == (0, 1000)
                  and H.stale({"kind": "audio", "damaged": True})
                  and not H.stale({"kind": "audio", "damaged": True,
                                   "checks": H.CHECKS})
                  and not H.stale({"kind": "audio", "damaged": False,
                                   "flac_check": "ok"}))
            return ok, "%s | %s | %s | %s | %s | %s" % (v20, v0, vn, vs,
                                                       cleaned, cleaned_nt)
        record("M2", "FLAC checks decline what they cannot verify",
               m2_declines)

        # ================================ M3: quality truth (quality.py)
        measured = {}

        def quality_of(letter, extra=()):
            if letter in measured and not extra:
                return measured[letter]
            if letter == "C":
                make_drive_c()
            _, _, hpath, _ = hash_drive(letter) if letter == "C" \
                else hashes_of(letter)
            out = os.path.join(work, "quality_%s.jsonl" % letter)
            rc, text = run_py(QUALITY, ["--root", drive[letter],
                                        "--volume", vid[letter],
                                        "--probe", scan_drive(letter)[2],
                                        "--hashes", hpath, "--out", out]
                              + list(extra))
            res = (rc, {r["path"]: r for r in jsonl(out)}, out, text)
            if not extra:
                measured[letter] = res
            return res

        def flagged(letter, rel):
            return quality_of(letter)[1].get(rel, {}).get("flags")

        def m3_case(case, flag):
            def check():
                rels = [r[1] for r in cases[case]["files"]]
                letter = cases[case]["files"][0][0]
                got = {r: flagged(letter, r) for r in rels}
                return all(v == [flag] for v in got.values()), str(got)
            return check
        record("M3", "case 5: fake FLAC flagged suspect_lossy_origin",
               m3_case("5", "suspect_lossy_origin"))
        record("M3", "case 6a: padded file flagged suspect_padded",
               m3_case("6a", "suspect_padded"))
        record("M3", "case 6b: upsampled file flagged suspect_upsampled",
               m3_case("6b", "suspect_upsampled"))

        def m3_no_false_flags():
            # synthetic white noise is flat to Nyquist; brown noise falls 6 dB
            # an octave, as much real music does, and is the harder case
            suspect = {r[1] for c in ("5", "6a", "6b")
                       for r in cases[c]["files"]}
            wrong, n = [], 0
            for letter in "ABC":
                rc, rows, _, text = quality_of(letter)
                if rc:
                    return False, text[-120:]
                for path, r in rows.items():
                    if r.get("skipped"):
                        continue
                    n += 1
                    want = []
                    if path in suspect:
                        continue
                    if letter == "C" and path.startswith("quality/fake"):
                        want = ["suspect_lossy_origin"]
                    if letter == "C" and path.startswith("quality/up"):
                        want = ["suspect_upsampled"]
                    if r.get("error") or r.get("flags") != want:
                        wrong.append("%s:%s %s" % (letter, path,
                                                   r.get("flags")))
            return n > 25 and not wrong, "%d measured; wrong: %s" % (
                n, wrong[:4])
        record("M3", "genuine files unflagged, brown-noise fakes flagged",
               m3_no_false_flags)

        def m3_damaged_skipped():
            a = quality_of("A")[1].get(cases["11"]["files"][0][1], {})
            c = quality_of("C")[1].get("flipped.flac", {})
            return (a.get("skipped") == "damaged" and "windows" not in a
                    and c.get("skipped") == "damaged",
                    "%s / %s" % (a.get("skipped"), c.get("skipped")))
        record("M3", "damaged files are listed, never measured",
               m3_damaged_skipped)

        def m3_rederive():
            sys.path.insert(0, PKG)
            import quality as Q
            rc, rows, _, _ = quality_of("B")
            fake = rows[cases["5"]["files"][0][1]]
            strict, _ = Q.flags_for(fake, {"lossy_cliff_db": 200})
            again, _ = Q.flags_for(fake)
            rc2, _, _, text = quality_of("B", ["--workers", "1"])
            return (strict == [] and again == fake["flags"] and rc2 == 0
                    and ", 0 to measure" in text,
                    "strict %s, default %s; %s" % (strict, again,
                                                   text.splitlines()[0][-40:]))
        record("M3", "flags re-derive from stored values; reruns reuse",
               m3_rederive)

        # ============================ M3: the identity ladder (identity.py)
        idbuilt = {}

        def vol_dir(letter):
            """The volume's outputs side by side, as cratedigger keeps them."""
            d = os.path.join(work, "vols", vid[letter])
            os.makedirs(d, exist_ok=True)
            shutil.copyfile(scan_drive(letter)[2],
                            os.path.join(d, "raw_probe.jsonl"))
            hpath = (hash_drive(letter) if letter == "C"
                     else hashes_of(letter))[2]
            shutil.copyfile(hpath, os.path.join(d, "hashes.jsonl"))
            shutil.copyfile(quality_of(letter)[2],
                            os.path.join(d, "quality.jsonl"))
            return os.path.join(d, "raw_probe.jsonl")

        def build_identity(raws, key):
            if key not in idbuilt:
                out = os.path.join(work, "idbuild_" + key)
                args = []
                for r in raws:
                    args += ["--raw", r]
                rc, text = run_py(BUILD, args + ["--out", out])
                lib = {}
                if os.path.exists(os.path.join(out, "library.json")):
                    with open(os.path.join(out, "library.json"),
                              encoding="utf-8") as fh:
                        lib = json.load(fh)
                idbuilt[key] = (rc, lib, text, out)
            return idbuilt[key]

        def ident_ab():
            return build_identity([vol_dir("A"), vol_dir("B")], "AB")

        def release_of(lib, ref):
            letter, rel = ref
            folder = os.path.dirname(rel).replace("\\", "/")
            for r in lib.get("releases", []):
                if r["volume_id"] == vid[letter] and r["path"] == folder:
                    return r
            return None

        def cluster_with(lib, release_id):
            for c in lib.get("identity", {}).get("release_clusters", []):
                if release_id in c["releases"]:
                    return c
            return None

        def pair_rung(lib, case_a, case_b):
            ra = release_of(lib, cases[case_a]["files"][0])
            rb = release_of(lib, cases[case_b]["files"][0])
            c = cluster_with(lib, ra["release_id"]) if ra else None
            if not c or not rb:
                return None, None, c
            want = {ra["release_id"], rb["release_id"]}
            for p in c["pairs"]:
                if {p["a"], p["b"]} == want:
                    return p["rung"], p["relation"], c
            return None, None, c

        def m3_rung(case, rung):
            def check():
                rc, lib, text, _ = ident_ab()
                got, rel, c = pair_rung(lib, "1", case)
                return (rc == 0 and got == rung and rel == "same"
                        and c["preselect"] is True,
                        "rung %s, %s, preselect %s %s" % (
                            got, rel, c and c["preselect"],
                            text[-100:] if rc else ""))
            return check
        record("M3", "case 2: renamed copy is a rung 1 duplicate",
               m3_rung("2", 1))
        record("M3", "case 3: retagged copy is a rung 2 duplicate",
               m3_rung("3", 2))

        # ---- rung 3 on real audio: fingerprint.py --volume with fpcalc.
        # ident_ab() above never sees fingerprints (vol_dir copies none), so
        # its checks mean the same whether or not fpcalc is installed.
        have_fpcalc = bool(shutil.which("fpcalc"))
        printed = {}

        def fingerprint_drive(letter, out=None, env_extra=None, extra=()):
            out = out or os.path.join(work, "fp_%s.jsonl" % letter)
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            env["CRATEDIGGER_VOLUME_MAP"] = json.dumps(base_map)
            env.update(env_extra or {})
            p = subprocess.run(
                [sys.executable, FINGERPRINT, "--root", drive[letter],
                 "--volume", vid[letter], "--probe", scan_drive(letter)[2],
                 "--out", out] + list(extra),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            return (p.returncode, {r["path"]: r for r in jsonl(out)}, out,
                    p.stdout.decode("utf-8", "replace"))

        def fingerprints_of(letter):
            if not have_fpcalc:
                raise Skip("fpcalc (Chromaprint) is not installed")
            if letter not in printed:
                printed[letter] = fingerprint_drive(letter)
            return printed[letter]

        def ident_ab_fp():
            raws = []
            for letter in "AB":
                src = os.path.dirname(vol_dir(letter))
                d = os.path.join(work, "vols_fp", vid[letter])
                os.makedirs(d, exist_ok=True)
                for f in ("raw_probe.jsonl", "hashes.jsonl", "quality.jsonl"):
                    shutil.copyfile(os.path.join(src, f), os.path.join(d, f))
                shutil.copyfile(fingerprints_of(letter)[2],
                                os.path.join(d, "fingerprints.jsonl"))
                raws.append(os.path.join(d, "raw_probe.jsonl"))
            return build_identity(raws, "ABfp")

        def m3_case4():
            sys.path.insert(0, PKG)
            import identity as I
            rc, lib, text, _ = ident_ab_fp()
            got, rel, c = pair_rung(lib, "1", "4")
            fake, frel, _ = pair_rung(lib, "1", "5")
            if not c:
                return False, "no cluster; %s" % text[-200:]
            lossy = {release_of(lib, cases[k]["files"][0])["release_id"]
                     for k in ("4", "5")}
            d = I.duplicates_for(lib, c["id"], c["keeper"])
            dup = {x["track"]: x["rung"] for x in d["duplicates"]}
            tid = {(t["volume_id"], t["path"]): t["track_id"]
                   for r in lib["releases"] for t in r["tracks"]}
            want = [tid[(vid[k], f)] for case in ("4", "5")
                    for k, f in cases[case]["files"]]
            return (rc == 0 and got == 3 and rel == "same" and fake == 3
                    and c["keeper"] not in lossy and c["preselect"] is True
                    and all(dup.get(t) == 3 for t in want),
                    "rung %s %s, fake rung %s, keeper %s, preselect %s, "
                    "%d/%d duplicates at rung 3" % (
                        got, rel, fake, c["keeper"] in lossy, c["preselect"],
                        sum(1 for t in want if dup.get(t) == 3), len(want)))
        record("M3", "case 4: lossy copy is a rung 3 duplicate", m3_case4)

        def m3_tracks_stay_apart():
            # the three tracks of Album One are three recordings: rung 3
            # must not merge them, and nothing unrelated joins the cluster
            rc, lib, _, _ = ident_ab_fp()
            ra = release_of(lib, cases["1"]["files"][0])
            c = cluster_with(lib, ra["release_id"])
            recs = {t["identity"]["recording"]
                    for r in lib["releases"] if r["release_id"] in
                    c["releases"] for t in r["tracks"]}
            album = {release_of(lib, cases[k]["files"][0])["release_id"]
                     for k in ("1", "2", "3", "4", "5")}
            others = set(c["releases"]) - album
            strays = [r["path"] for r in lib["releases"]
                      if r["release_id"] in others
                      and not any(t["path"] == cases["12"]["info"]
                                  ["mislabelled"] for t in r["tracks"])]
            return (len(recs) == 3 and not strays,
                    "%d recordings; strays %s" % (len(recs), strays))
        record("M3", "rung 3 keeps different recordings apart",
               m3_tracks_stay_apart)

        def m3_fp_rows():
            sys.path.insert(0, PKG)
            import identity as I
            rc, rows, _, text = fingerprints_of("A")
            orig = [rows.get(f, {}) for _k, f in cases["1"]["files"]]
            ints = [v for r in orig if r.get("raw") for v in I.unpack(r["raw"])]
            short = [r for r in rows.values()
                     if r.get("skipped") == "too short to fingerprint"]
            return (rc == 0 and all(r.get("frames", 0) >= 40 for r in orig)
                    and all(r.get("fpcalc") for r in orig) and ints
                    and min(ints) >= 0 and max(ints) <= 0xFFFFFFFF
                    and len(short) >= 5,
                    "rc %s; frames %s; %d too short" % (
                        rc, [r.get("frames") for r in orig], len(short)))
        record("M3", "fingerprints stored raw, unsigned; short tracks listed",
               m3_fp_rows)

        def m3_fp_resume():
            rc0, _, full, _ = fingerprints_of("A")
            part = os.path.join(work, "fp_A_resumed.jsonl")
            rc1, rows1, _, _ = fingerprint_drive("A", out=part, env_extra={
                "CRATEDIGGER_TEST_FP_STOP_AFTER": "3"})
            rc2, _, _, text = fingerprint_drive("A", out=part)
            with open(full, "rb") as a, open(part, "rb") as b:
                same = a.read() == b.read()
            return (rc1 == 3 and len(rows1) == 3 and rc2 == 0 and same
                    and "3 already fingerprinted" in text,
                    "stopped rc %s with %d rows; resumed rc %s; identical %s"
                    % (rc1, len(rows1), rc2, same))
        record("M3", "an interrupted fingerprint run resumes to the same "
               "result", m3_fp_resume)

        def m3_fp_missing():
            out = os.path.join(work, "fp_missing.jsonl")
            rc, _, _, text = fingerprint_drive(
                "A", out=out, extra=["--fpcalc",
                                     os.path.join(work, "no-fpcalc")])
            return (rc == 2 and not os.path.exists(out)
                    and "fpcalc not found" in text,
                    "rc %s; wrote %s" % (rc, os.path.exists(out)))
        record("M3", "without fpcalc, fingerprinting says so and writes "
               "nothing", m3_fp_missing)

        def m3_without_fingerprints():
            # without fpcalc the lossy and fake copies of Album One can only
            # be told apart by length: a review cluster, nothing preselected
            rc, lib, _, _ = ident_ab()
            want = {release_of(lib, cases[c]["files"][0])["release_id"]
                    for c in ("1", "4", "5")}
            rev = [c for c in lib["identity"]["review_clusters"]
                   if c["rung"] == 4 and want <= set(c["releases"])]
            joined = [c for c in lib["identity"]["release_clusters"]
                      if set(c["releases"]) & (want - {next(iter(
                          [release_of(lib, cases["1"]["files"][0])
                           ["release_id"]]))})]
            return (len(rev) == 1 and rev[0]["preselect"] is False
                    and not joined, "%d rung 4 clusters; %d joined" % (
                        len(rev), len(joined)))
        record("M3", "cases 4, 5 without fingerprints: rung 4, for review",
               m3_without_fingerprints)

        def m3_superset():
            rc, lib, _, _ = ident_ab()
            a = release_of(lib, cases["10"]["files"][0])
            b = release_of(lib, cases["10"]["files"][-1])
            c = cluster_with(lib, a["release_id"])
            bonus = [t["track_id"] for t in b["tracks"]
                     if t["filename"] == "03 Bonus.flac"]
            dup = {d["track"]: d["of"] for d in (c or {}).get("duplicates",
                                                             [])}
            b_ids = {t["track_id"] for t in b["tracks"]}
            ok = (c and c["keeper"] == b["release_id"]
                  and c["keeper_reason"].startswith("it holds more")
                  and c["preselect"] is True
                  and set(dup) == {t["track_id"] for t in a["tracks"]}
                  and set(dup.values()) <= b_ids
                  and bonus and bonus[0] not in dup
                  and c["pairs"][0]["relation"] in ("subset", "superset"))
            return ok, "keeper %s (%s); %d duplicates" % (
                c and c["keeper"] == b["release_id"],
                c and c["keeper_reason"], len(dup))
        record("M3", "case 10: deluxe copy is a superset", m3_superset)

        def m3_never_merged():
            rc, lib, _, _ = ident_ab()
            # a release's cases are those of its tracks (case 13 leaves junk
            # files in Album One's folder; they are not tracks)
            at = {}
            for case, info in cases.items():
                for letter, rel in info["files"]:
                    at[(vid[letter], rel.replace("\\", "/"))] = case
            case_of = {}
            for r in lib["releases"]:
                for t in r["tracks"]:
                    if (t["volume_id"], t["path"]) in at:
                        case_of.setdefault(r["release_id"], set()).add(
                            at[(t["volume_id"], t["path"])])
            families = ({"1", "2", "3", "4", "5"}, {"10"}, {"14"})
            bad = []
            for c in lib["identity"]["release_clusters"]:
                got = set().union(*(case_of.get(r, {"?"})
                                    for r in c["releases"]))
                if not any(got <= f for f in families):
                    bad.append(sorted(got))
                keeper = {t["track_id"] for r in lib["releases"]
                          if r["release_id"] == c["keeper"]
                          for t in r["tracks"]}
                if any(d["of"] not in keeper for d in c["duplicates"]):
                    bad.append("duplicate of a non-keeper in %s" % c["id"])
            return not bad and len(lib["identity"]["release_clusters"]) >= 2,\
                "bad: %s" % bad[:3]
        record("M3", "no two distinct albums merged; duplicates point at "
               "keepers", m3_never_merged)

        def m3_evidence():
            rc, lib, _, out = ident_ab()
            a = release_of(lib, cases["1"]["files"][0])
            c = cluster_with(lib, a["release_id"])
            keeper = [r for r in lib["releases"]
                      if r["release_id"] == c["keeper"]][0]
            hint = keeper.get("evidence", {}).get("folder_genre", [])
            jazz = [h for h in hint if h["value"] == "Jazz"
                    and any(":Jazz/" in s for s in h["sources"])]
            titles = [x for x in c["conflicts"] if x["field"] == "title"
                      and x["scope"] == "recording"]
            with open(os.path.join(out, "identity_conflicts.csv"),
                      encoding="utf-8-sig") as fh:
                sheet = fh.read()
            return (jazz and len(titles) == 3 and "(Remaster)" in sheet,
                    "jazz hint %s, %d title conflicts" % (bool(jazz),
                                                          len(titles)))
        record("M3", "evidence merged with sources; conflicts to a sheet",
               m3_evidence)

        def m3_legacy_untouched():
            rc, lib, _ = build(["A"])
            return rc == 0 and "identity" not in lib and not any(
                "identity" in r for r in lib.get("releases", [])), \
                "identity section present without checksums"
        record("M3", "no checksums: no identity section, manifest as before",
               m3_legacy_untouched)

        def m3_page():
            rc, lib, _, out = ident_ab()
            page = os.path.join(out, "duplicates.html")
            rc1, t1 = run_py(os.path.join(PKG, "duplicates_app.py"),
                             ["--manifest", os.path.join(out, "library.json"),
                              "--out", page])
            with open(page, encoding="utf-8") as fh:
                html = fh.read()
            data = json.loads(html.split("const DATA = ", 1)[1]
                              .split(";\n", 1)[0])
            pre = {c["id"]: c["preselect"] for c in
                   lib["identity"]["release_clusters"]}
            wrong = [c["id"] for c in data["clusters"]
                     if (c["keep"] >= 0) != pre.get(c["id"], False)]
            # one library folder: the page and its script as they were
            legacy = os.path.join(work, "legacy_library.json")
            with open(legacy, "w", encoding="utf-8") as fh:
                json.dump({"releases": [{"release_id": "r1", "volume_id":
                                         "legacy", "path": "a", "tracks": []}],
                           "duplicate_candidates": [{
                               "kind": "identical_content",
                               "confidence": "high", "key": "Album",
                               "paths": ["a", "b"], "volume_ids":
                               ["legacy", "legacy"],
                               "quality": ["Redbook", "Redbook"],
                               "sizes": [10, 10],
                               "reclaimable_bytes": 10}]}, fh)
            page0 = os.path.join(work, "legacy_dups.html")
            rc2, t2 = run_py(os.path.join(PKG, "duplicates_app.py"),
                             ["--manifest", legacy, "--out", page0,
                              "--root", drive["A"]])
            script = os.path.exists(page0) and "Build removal script" in open(
                page0, encoding="utf-8").read()
            ok = (rc1 == 0 and not wrong and "Build removal script" not in html
                  and "duplicates_decisions.csv" in html
                  # the page names the keeper, never duplicate tracks
                  and "'keep' : 'other'" in html and "'duplicate'" not in html
                  and any(c["rung"] >= 4 and c["keep"] < 0
                          for c in data["clusters"])
                  and rc2 == 0 and script)
            return ok, "%d clusters, wrong preselection %s; legacy rc %s" % (
                len(data["clusters"]), wrong, rc2)
        record("M3", "duplicates page: rung, reasons, decisions CSV, no "
               "script", m3_page)

        # a synthetic volume: probe, checksums and fingerprints written
        # directly, for what the fixture cannot make without fpcalc
        def synthetic():
            sys.path.insert(0, PKG)
            import identity as I
            sv = "vol-test-S"
            d = os.path.join(work, "vols", sv)
            os.makedirs(d, exist_ok=True)
            rnd = random.Random(7)
            probe, hashes, fps = [], [], []

            def fp_random():
                return [rnd.getrandbits(32) for _ in range(300)]

            def flipped(fp, positions):
                out = list(fp)
                for pos in positions:
                    out[pos // 32] ^= 1 << (pos % 32)
                return out

            def add(path, dur, codec, family, sha, md5, fp=None, **extra):
                n = len(probe) + 1
                probe.append({"path": path, "volume_id": sv, "size": 1000 + n,
                              "mtime": 1, "kind": "audio", "codec": codec,
                              "duration": "%.2f" % dur, "sample_rate": "44100",
                              "channels": 2, "bits_per_raw_sample":
                              "16" if family == "lossless" else None,
                              "tags": {"TITLE": os.path.basename(path),
                                       "ALBUM": os.path.dirname(path)}})
                h = {"path": path, "volume_id": sv, "kind": "audio",
                     "size": 1000 + n, "mtime": 1, "sha256": sha,
                     "audio_md5": md5, "family": family, "ffmpeg": "test",
                     "audio_md5_exact": family == "lossless",
                     "decoded_samples": int(dur * 44100), "damaged": False}
                h.update(extra)
                hashes.append(h)
                if fp is not None:
                    fps.append({"path": path, "volume_id": sv,
                                "size": 1000 + n, "mtime": 1,
                                "duration": dur, "raw": I.pack(fp)})

            def uid():
                return "%032x" % rnd.getrandbits(128)

            # 1: lossless two tracks against a lossy copy with a bonus
            t1, t2 = fp_random(), fp_random()
            pos = rnd.sample(range(9600), 288)       # 3% of the bits
            add("Sup/Lossless/01.flac", 200, "flac", "lossless", uid(), uid(),
                t1)
            add("Sup/Lossless/02.flac", 230, "flac", "lossless", uid(), uid(),
                t2)
            add("Sup/Lossy/01.mp3", 200.05, "mp3", "lossy", uid(), uid(),
                flipped(t1, pos))
            add("Sup/Lossy/02.mp3", 230.05, "mp3", "lossy", uid(), uid(),
                flipped(t2, pos))
            add("Sup/Lossy/03 bonus.mp3", 260, "mp3", "lossy", uid(), uid(),
                fp_random())
            # 2: X ~ Y ~ Z, but X and Z apart: must not chain
            x = fp_random()
            s1 = rnd.sample(range(9600), 1152)
            y = flipped(x, s1[:576])
            z = flipped(y, s1[576:])
            add("Chain/X/01.flac", 300, "flac", "lossless", uid(), uid(), x)
            add("Chain/Y/01.flac", 300.5, "flac", "lossless", uid(), uid(), y)
            add("Chain/Z/01.flac", 301, "flac", "lossless", uid(), uid(), z)
            # 3: two unrelated albums ending in the same digital silence
            samples = 44100 * 5
            zero = hashlib.md5(bytes(samples * 2 * 4)).hexdigest()
            for album, base in (("Quiet/A", 400), ("Quiet/B", 420)):
                add(album + "/01.flac", base, "flac", "lossless", uid(), uid())
                add(album + "/02.flac", base + 7, "flac", "lossless", uid(),
                    uid())
                add(album + "/03 silence.flac", 5, "flac", "lossless", uid(),
                    zero, decoded_samples=samples)
            # 4: a damaged FLAC keeps its original's header MD5
            for n, base in ((1, 500), (2, 530), (3, 560)):
                same, head = uid(), uid()
                add("Dmg/Good/0%d.flac" % n, base, "flac", "lossless", uid(),
                    same, flac_md5=head, flac_check="ok")
                if n == 1:
                    # same header MD5, audio never checked against it
                    add("Unverified/01.flac", base, "flac", "lossless", uid(),
                        uid(), flac_md5=head,
                        flac_check="not checked: 20-bit, 2 channels")
                if n == 2:
                    add("Dmg/Bad/02.flac", base, "flac", "lossless", uid(),
                        uid(), flac_md5=head, flac_check="mismatch",
                        damaged=True)
                else:
                    add("Dmg/Bad/0%d.flac" % n, base, "flac", "lossless",
                        uid(), same, flac_md5=head, flac_check="ok")
            # 6: a lossless subset wins at rung 1 over a deluxe copy whose
            # bonus track is lossy -- the bonus must survive any keeper
            for n, base in ((1, 700), (2, 730)):
                sha, md5 = uid(), uid()
                add("Sub/Lossless/0%d.flac" % n, base, "flac", "lossless",
                    sha, md5)
                add("Sub/Deluxe/0%d.flac" % n, base, "flac", "lossless", sha,
                    md5)
            add("Sub/Deluxe/03 bonus.mp3", 760, "mp3", "lossy", uid(), uid())
            # 7: a truncated FLAC fingerprints like its original; kept by
            # hand, it must not make the intact copy a "duplicate"
            f = fp_random()
            add("Trunc/Intact/01.flac", 800, "flac", "lossless", uid(), uid(),
                f, flac_check="ok", flac_md5=uid())
            add("Trunc/Cut/01.flac", 800, "flac", "lossless", uid(), uid(),
                flipped(f, rnd.sample(range(9600), 96)), flac_check="mismatch",
                flac_md5=uid(), damaged=True)
            # 5: two lossless copies told apart only by a quality flag
            qual = []
            for n, base in ((1, 600), (2, 640), (3, 680)):
                f = fp_random()
                bits = rnd.sample(range(9600), 192)
                for copy, levels in (("Flag/Clean", (-20, -25, -26, -27)),
                                     ("Flag/Lowpassed", (-20, -30, -50, -80))):
                    path = "%s/0%d.flac" % (copy, n)
                    add(path, base, "flac", "lossless", uid(), uid(),
                        f if copy == "Flag/Clean" else flipped(f, bits))
                    ref, b14, b16, b19 = levels
                    qual.append({"path": path, "volume_id": sv,
                                 "sample_rate": 44100, "container_bits": 16,
                                 "windows": [{"ref": ref, "b14": b14,
                                              "b16": b16, "b19": b19,
                                              "all": -15, "bits": 16,
                                              "silent": False}]})
            for name, rows in (("raw_probe.jsonl", probe),
                               ("hashes.jsonl", hashes),
                               ("fingerprints.jsonl", fps),
                               ("quality.jsonl", qual)):
                with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
                    for r in rows:
                        fh.write(json.dumps(r) + "\n")
            rc, lib, text, _ = build_identity(
                [os.path.join(d, "raw_probe.jsonl")], "S")
            rel = {r["path"]: r for r in lib.get("releases", [])}
            tid = {t["path"]: t["track_id"] for r in lib.get("releases", [])
                   for t in r["tracks"]}
            return rc, lib, rel, tid, text

        syn = {}

        def synth():
            if not syn:
                syn["v"] = synthetic()
            return syn["v"]

        def m3_bonus_kept():
            rc, lib, rel, tid, text = synth()
            if rc:
                return False, text[-200:]
            c = cluster_with(lib, rel["Sup/Lossless"]["release_id"])
            dup = {d["track"]: d for d in (c or {}).get("duplicates", [])}
            ok = (c and c["rung"] == 3
                  and c["keeper"] == rel["Sup/Lossless"]["release_id"]
                  and c["decided_by"] == "lossless"
                  and c["preselect"] is False
                  and set(dup) == {tid["Sup/Lossy/01.mp3"],
                                   tid["Sup/Lossy/02.mp3"]}
                  and c["unique"] == [tid["Sup/Lossy/03 bonus.mp3"]])
            return ok, "cluster %s: rung %s, %s, preselect %s, unique %s" % (
                bool(c), c and c["rung"], c and c["decided_by"],
                c and c["preselect"], c and len(c["unique"]))
        record("M3", "rung 3: a lossy superset's bonus track is kept",
               m3_bonus_kept)

        def m3_no_chain():
            rc, lib, rel, tid, _ = synth()
            three = {tid["Chain/%s/01.flac" % k] for k in "XYZ"}
            recs = [set(r["tracks"]) & three
                    for r in lib["identity"]["recordings"]]
            sizes = sorted(len(x) for x in recs if x)
            return sizes == [2], "recordings over X, Y, Z: %s" % sizes
        record("M3", "rung 3 does not chain X~Y~Z when X and Z differ",
               m3_no_chain)

        def m3_silence():
            rc, lib, rel, tid, _ = synth()
            a, b = rel["Quiet/A"]["release_id"], rel["Quiet/B"]["release_id"]
            sil = [r for r in lib["identity"]["recordings"]
                   if tid["Quiet/A/03 silence.flac"] in r["tracks"]]
            joined = any({a, b} <= set(c["releases"])
                         for c in lib["identity"]["release_clusters"])
            return (len(sil) == 1 and sil[0]["silent"] and not joined,
                    "silent group %s, albums joined %s" % (
                        bool(sil and sil[0]["silent"]), joined))
        record("M3", "shared digital silence relates no albums", m3_silence)

        def m3_damaged():
            rc, lib, rel, tid, _ = synth()
            c = cluster_with(lib, rel["Dmg/Good"]["release_id"])
            dup = {d["track"] for d in (c or {}).get("duplicates", [])}
            bad2 = tid["Dmg/Bad/02.flac"]
            unver = tid["Unverified/01.flac"]
            ok = (c and c["keeper"] == rel["Dmg/Good"]["release_id"]
                  and not any(unver in r["tracks"]
                              for r in lib["identity"]["recordings"])
                  and c["preselect"] is False and bad2 not in dup
                  and bad2 in c["unique"]
                  and not any(bad2 in r["tracks"]
                              for r in lib["identity"]["recordings"]))
            return ok, "keeper good %s, preselect %s, %s" % (
                c and c["keeper"] == rel["Dmg/Good"]["release_id"],
                c and c["preselect"], c and c["preselect_reason"])
        record("M3", "damaged or unverified FLACs never match by header "
               "MD5; damaged never wins", m3_damaged)

        def m3_flag_decided():
            rc, lib, rel, tid, _ = synth()
            c = cluster_with(lib, rel["Flag/Clean"]["release_id"])
            return (c and c["keeper"] == rel["Flag/Clean"]["release_id"]
                    and c["decided_by"] == "quality_flag"
                    and c["preselect"] is False
                    and "quality flag" in c["preselect_reason"],
                    "%s / preselect %s" % (c and c["decided_by"],
                                           c and c["preselect"]))
        record("M3", "a keeper chosen by a quality flag is not preselected",
               m3_flag_decided)

        def m3_duplicates_for():
            sys.path.insert(0, PKG)
            import identity as I
            rc, lib, rel, tid, _ = synth()
            _, ab, _, _ = ident_ab()
            wrong = []
            # the planner's answer for identity's own keeper is the stored one
            for m in (lib, ab):
                for c in m["identity"]["release_clusters"]:
                    got = I.duplicates_for(m, c["id"], c["keeper"])
                    if got != {"duplicates": c["duplicates"],
                               "unique": c["unique"]}:
                        wrong.append("differs for %s" % c["id"])
                # below rung 3 nothing is a duplicate, whoever is kept
                for c in m["identity"]["review_clusters"]:
                    for k in c["releases"]:
                        if I.duplicates_for(m, c["id"], k)["duplicates"]:
                            wrong.append("review %s keeps %s" % (c["id"], k))
            sub = cluster_with(lib, rel["Sub/Lossless"]["release_id"])
            bonus = tid["Sub/Deluxe/03 bonus.mp3"]
            as_ranked = I.duplicates_for(lib, sub["id"], sub["keeper"])
            deluxe = I.duplicates_for(lib, sub["id"],
                                      rel["Sub/Deluxe"]["release_id"])
            ok = (not wrong and sub["rung"] == 1
                  and sub["keeper"] == rel["Sub/Lossless"]["release_id"]
                  and sub["preselect"] is True
                  and as_ranked["unique"] == [bonus]
                  and bonus not in {d["track"] for d in
                                    as_ranked["duplicates"]}
                  and len(deluxe["duplicates"]) == 2
                  and deluxe["unique"] == [])
            return ok, "wrong %s; subset keeper unique %s" % (
                wrong[:3], len(as_ranked["unique"]))
        record("M3", "duplicates_for: per track for any keeper, none below "
               "rung 3", m3_duplicates_for)

        def m3_damaged_keeper():
            sys.path.insert(0, PKG)
            import identity as I
            rc, lib, rel, tid, _ = synth()
            c = cluster_with(lib, rel["Trunc/Intact"]["release_id"])
            cut = I.duplicates_for(lib, c["id"],
                                   rel["Trunc/Cut"]["release_id"])
            intact = I.duplicates_for(lib, c["id"],
                                      rel["Trunc/Intact"]["release_id"])
            ok = (c["rung"] == 3
                  and c["keeper"] == rel["Trunc/Intact"]["release_id"]
                  and cut == {"duplicates": [],
                              "unique": [tid["Trunc/Intact/01.flac"]]}
                  and [d["track"] for d in intact["duplicates"]]
                  == [tid["Trunc/Cut/01.flac"]])
            return ok, "keeping the cut copy: %s" % cut
        record("M3", "an intact track is never a duplicate of a damaged one",
               m3_damaged_keeper)
        # ===================================== M4: the plan (plan.py)
        # A project with drives A and B as sources, a folder standing in for
        # the NAS, and two record folders, each on its own (mapped) drive.
        m4dir = os.path.join(work, "m4")
        m4 = {}

        def snapshot(root):
            out = {}
            for d, _subs, fs in os.walk(root):
                for f in fs:
                    st = os.lstat(os.path.join(d, f))
                    out[os.path.relpath(os.path.join(d, f), root)] = (
                        st.st_size, st.st_mtime)
            return out

        def m4_map(extra=None):
            m = dict(base_map)
            m.update({os.path.join(m4dir, "nas"): "vol-test-N",
                      os.path.join(m4dir, "recs1"): "vol-test-R1",
                      os.path.join(m4dir, "recs2"): "vol-test-R2",
                      os.path.join(m4dir, "project"): "vol-test-W"})
            m.update(extra or {})
            return m

        def m4_vol_dirs(out, all_files=True):
            for letter in "AB":
                vd = os.path.join(out, "volumes", vid[letter])
                os.makedirs(vd, exist_ok=True)
                census_drive(letter)
                shutil.copyfile(os.path.join(work, "census_%s.jsonl"
                                             % letter),
                                os.path.join(vd, "census.jsonl"))
                shutil.copyfile(scan_drive(letter)[2],
                                os.path.join(vd, "raw_probe.jsonl"))
                if all_files:
                    hash_drive(letter, extra=["--all"],
                               out=os.path.join(vd, "hashes.jsonl"))
                else:
                    shutil.copyfile(hashes_of(letter)[2],
                                    os.path.join(vd, "hashes.jsonl"))
                shutil.copyfile(quality_of(letter)[2],
                                os.path.join(vd, "quality.jsonl"))
            return run_py(BUILD, [
                "--raw", os.path.join(out, "volumes", vid["A"],
                                      "raw_probe.jsonl"),
                "--raw", os.path.join(out, "volumes", vid["B"],
                                      "raw_probe.jsonl"), "--out", out])

        def m4_config(records, name="cratedigger.json", proj=None):
            proj = proj or os.path.join(m4dir, "project")
            cfg = {"mode": "library", "output": "output", "volumes": [
                {"id": vid["A"], "alias": "laptop", "role": "source"},
                {"id": vid["B"], "alias": "tower", "role": "source"},
                {"id": "vol-test-N", "alias": "nas", "role": "primary",
                 "last_mount": os.path.join(m4dir, "nas")}],
                "records": records}
            path = os.path.join(proj, name)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=1)
            return path

        def m4_project():
            if not m4:
                proj = os.path.join(m4dir, "project")
                out = os.path.join(proj, "output")
                for d in ("nas", "recs1", "recs2"):
                    os.makedirs(os.path.join(m4dir, d), exist_ok=True)
                os.makedirs(out, exist_ok=True)
                m4["before"] = {k: snapshot(drive[k]) for k in "AB"}
                rc, text = m4_vol_dirs(out)
                m4.update(proj=proj, out=out, build=(rc, text),
                          cfg=m4_config([os.path.join(m4dir, "recs1"),
                                         os.path.join(m4dir, "recs2")]))
            return m4

        def plan_run(run_id, cfg=None, extra=(), mapping=None, out=None):
            p = m4_project()
            return run_py(PLAN, ["--config", cfg or p["cfg"],
                                 "--out", out or p["out"],
                                 "--run-id", run_id] + list(extra),
                          mapping or m4_map())

        def sheets(folder):
            got = {}
            for name in ("files", "copies", "duplicates", "volumes"):
                path = os.path.join(folder, name + ".csv")
                if os.path.exists(path):
                    with open(path, encoding="utf-8-sig", newline="") as fh:
                        got[name] = list(csv.DictReader(fh))
            path = os.path.join(folder, "plan.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    got["plan"] = json.load(fh)
            return got

        planned = {}

        def main_plan():
            if "main" not in planned:
                p = m4_project()
                rc, text = plan_run("r1")
                folder = os.path.join(p["out"], "plan", "r1")
                planned["main"] = (rc, text, folder, sheets(folder))
            return planned["main"]

        def by_src(sh, letter, rel):
            return next((f for f in sh.get("files", [])
                         if f["volume_id"] == vid[letter]
                         and f["path"] == rel), {})

        def m4_case14():
            rc, text, folder, sh = main_plan()
            rows = [by_src(sh, k, f) for k, f in cases["14"]["files"]]
            copies = {(c["source_volume_id"], c["source_path"]): c
                      for c in sh.get("copies", [])}
            got = [copies.get((r.get("volume_id"), r.get("path")), {})
                   for r in rows]
            dests = [c.get("dest_path", "") for c in got]
            bad = [d for d in dests if not d or any(ch in d for ch in
                                                    ':*?"<>|\\')
                   or unicodedata.normalize("NFC", d) != d]
            info = cases["14"]["info"]
            renamed = {c["source_path"]: c.get("rename_reason", "")
                       for c in got if c.get("renamed") == "yes"}
            want = [info[k] for k in ("illegal_chars", "nfd") if k in info]
            pair = [info[k] for k in ("case_lower", "case_upper")
                    if k in info]
            # both spellings exist only on a case-sensitive filesystem; then
            # the second is renamed. A name that needs no change keeps it.
            pair_ok = (sum(1 for x in pair if x in renamed) == 1
                       if len(pair) == 2 else
                       all(x not in renamed for x in pair))
            folded = len({d.casefold() for d in dests}) == len(dests)
            return (rc == 0 and rows and not bad and folded and pair_ok
                    and all(renamed.get(x) for x in want),
                    "rc %s; %d files, renamed %s, bad %s; %s" % (
                        rc, len(rows), sorted(renamed), bad, text[-120:]))
        record("M4", "case 14: hard names renamed in the plan, logged",
               m4_case14)

        def m4_safe_names():
            # what a case-insensitive drive here cannot hold, checked directly
            sys.path.insert(0, PKG)
            import plan as P
            pl = P.Placer()
            a, _ = pl.album("r1", ["Music", "bach"])
            b, wb = pl.album("r2", ["Music", "Bach"])
            c, wc = pl.album("r3", ["music", "Mozart"])
            f1 = pl.file(a, ["01.flac"], "x", ("v", "1"))
            f2 = pl.file(a, ["01.FLAC"], "y", ("v", "2"))
            f3 = pl.file(a, ["01.flac"], "x", ("v", "3"))
            long_ = pl.file(a, ["n" * 300 + ".flac"], "z", ("v", "4"))
            con = P.safe_component("CON.flac")
            dots = P.safe_component("Album... ")
            nfd = P.safe_component(unicodedata.normalize("NFD", "Café"))
            plain = P.safe_component("01 Track.flac")
            got = {"case clash": b, "parent": c, "file clash": f2[0],
                   "identical": f3[2], "long": len(long_[0]),
                   "con": con[0], "dots": dots[0], "nfd": nfd[1],
                   "plain": plain}
            ok = (b == ["Music", "Bach (2)"] and wb
                  and c == ["Music", "Mozart"] and wc
                  and f1[0] == "Music/bach/01.flac"
                  and f2[0] == "Music/bach/01 (2).FLAC" and f2[1]
                  and f3[2] == ("v", "1")
                  and len(long_[0]) <= P.MAX_PATH
                  and long_[0].endswith(".flac")
                  and con[0] == "_CON.flac" and dots[0] == "Album"
                  and nfd[0] == "Caf\u00e9" and nfd[1]
                  and plain == ("01 Track.flac", []))
            return ok, str(got)
        record("M4", "names: case clashes, long paths, reserved names, NFC",
               m4_safe_names)

        def m4_layout():
            # Album One is kept from one of its copies; wherever it comes
            # from, its tags place it
            rc, _, _, sh = main_plan()
            one = by_src(sh, "A", cases["1"]["files"][0][1])
            dest = one.get("dest_path") or one.get("keeper_dest_path") or ""
            same = [by_src(sh, k, f) for k, f in cases["9"]["files"]]
            c1 = next((c for c in sh.get("copies", [])
                       if c["dest_path"] == dest), {})
            return (dest.startswith("Fixture Artist/2001 - Album One/")
                    and dest.endswith(".flac")
                    and "tags" in c1.get("placed_by", "")
                    and [r.get("dest_path") for r in same] == [
                        "_Unsorted/laptop/Music/Shared Path/Same Name/"
                        "01 Track.flac",
                        "_Unsorted/tower/Music/Shared Path/Same Name/"
                        "01 Track.flac"],
                   "%s; %s" % (dest, [r.get("dest_path") for r in same]))
        record("M4", "the layout uses agreed tags; others go to _Unsorted",
               m4_layout)

        def m4_accounting():
            rc, text, folder, sh = main_plan()
            rc2, check = run_py(PLAN, ["--check", folder], m4_map())
            census = {(vid[k], r["path"]) for k in "AB"
                      for r in census_drive(k)[1]}
            listed = [(f["volume_id"], f["path"]) for f in sh["files"]]
            statuses = {f["status"] for f in sh["files"]}
            skipped_ok = all(f["reason"] for f in sh["files"]
                             if f["status"] == "skipped")
            return (rc == 0 and rc2 == 0 and set(listed) == census
                    and len(listed) == len(census)
                    and statuses <= {"copy", "duplicate", "skipped"}
                    and skipped_ok and sh["plan"]["executable"],
                    "plan rc %s, check rc %s; %d listed of %d; %s" % (
                        rc, rc2, len(listed), len(census),
                        (check if rc2 else text)[-200:]))
        record("M4", "every census file is accounted for once; check passes",
               m4_accounting)

        def m4_kinds():
            rc, _, _, sh = main_plan()
            info = cases["12"]["info"]
            z = by_src(sh, "A", cases["12"]["files"][0][1])
            iso = by_src(sh, "A", cases["12"]["files"][1][1])
            junk = [by_src(sh, k, f) for k, f in cases["13"]["files"]]
            lost = by_src(sh, "A", info["mislabelled"])
            dmg = by_src(sh, "A", cases["11"]["files"][0][1])
            ok = (z.get("status") == "skipped" and "archive" in z["reason"]
                  and iso.get("status") == "copy"
                  and all(j.get("status") == "skipped" for j in junk)
                  and lost.get("status") == "copy"
                  and dmg.get("status") == "copy")
            return ok, "zip %s, iso %s, junk %s, no-extension %s, " \
                "truncated %s" % (z.get("status"), iso.get("status"),
                                  [j.get("status") for j in junk],
                                  lost.get("status"), dmg.get("status"))
        record("M4", "archives and junk skipped with reasons; no audio left",
               m4_kinds)

        def m4_restore_by_hand():
            # stand in for the copier, then restore drive B by hand from the
            # sheets, with csv and shutil.copy2 only
            rc, _, folder, _ = main_plan()
            nas = os.path.join(m4dir, "nas")
            with open(os.path.join(folder, "copies.csv"),
                      encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    src = os.path.join(drive[{v: k for k, v in vid.items()}
                                             [row["source_volume_id"]]],
                                       *row["source_path"].split("/"))
                    dst = os.path.join(nas, *row["dest_path"].split("/"))
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
            back = os.path.join(m4dir, "restored_B")
            exact = keeper = skipped = 0
            wrong = []
            with open(os.path.join(folder, "files.csv"),
                      encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    if row["volume_id"] != vid["B"]:
                        continue
                    if row["status"] == "skipped":
                        skipped += 1
                        continue
                    frm = row["dest_path"] or row["keeper_dest_path"]
                    dst = os.path.join(back, *row["path"].split("/"))
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(os.path.join(nas, *frm.split("/")), dst)
                    got = sha256(dst)
                    if row["status"] == "copy" or row["rung"] == "1":
                        orig = sha256(os.path.join(drive["B"],
                                                   *row["path"].split("/")))
                        if got == row["sha256"] == orig:
                            exact += 1
                        else:
                            wrong.append(row["path"])
                    elif got == row["keeper_sha256"]:
                        keeper += 1
                    else:
                        wrong.append(row["path"])
            return (rc == 0 and exact > 10 and keeper >= 3 and not wrong,
                    "%d exact, %d restored as their keeper, %d skipped; "
                    "wrong %s" % (exact, keeper, skipped, wrong[:3]))
        record("M4", "restore by hand: csv and copy2 rebuild drive B",
               m4_restore_by_hand)

        def volumes_inside(path, root):
            rel = os.path.relpath(os.path.realpath(path),
                                  os.path.realpath(root))
            return not rel.startswith(os.pardir)

        def m4_records():
            rc, text, folder, sh = main_plan()
            p = m4_project()
            copies = [os.path.join(m4dir, r, "r1") for r in ("recs1", "recs2")]
            same = []
            for c in copies:
                for name in ("files.csv", "plan.json", "SHA256SUMS.txt"):
                    with open(os.path.join(folder, name), "rb") as a, \
                            open(os.path.join(c, name), "rb") as b:
                        same.append(a.read() == b.read())
            before = sha256(os.path.join(copies[0], "files.csv"))
            rc2, again = plan_run("r1")
            after = sha256(os.path.join(copies[0], "files.csv"))
            outside = all(not volumes_inside(c, p["out"]) for c in copies)
            return (rc == 0 and all(same) and len(same) == 6
                    and "verified" in text and rc2 != 0
                    and "written once" in again and before == after
                    and outside and len(sh["plan"]["records"]) == 2,
                    "copies identical %s; rerun rc %s: %s" % (
                        all(same), rc2, again.strip()[-80:]))
        record("M4", "the record goes to every record folder, once, verified",
               m4_records)

        def m4_sums_tool():
            # the record checks without cratedigger, with the system's own
            # checksum tool
            rc, _, _, _ = main_plan()
            folder = os.path.join(m4dir, "recs1", "r1")
            for cmd in (["sha256sum", "-c"], ["shasum", "-a", "256", "-c"]):
                if shutil.which(cmd[0]):
                    break
            else:
                raise Skip("neither sha256sum nor shasum is installed")
            p = subprocess.run(cmd + ["SHA256SUMS.txt"], cwd=folder,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
            out = p.stdout.decode("utf-8", "replace")
            oks = [ln for ln in out.splitlines() if ln.endswith(": OK")]
            return (rc == 0 and p.returncode == 0 and len(oks) == 5,
                    "%s exit %s: %s" % (cmd[0], p.returncode,
                                        out.strip()[-120:]))
        record("M4", "the record checks with sha256sum alone", m4_sums_tool)

        def m4_relative_records():
            # a relative record folder is found from the config's folder,
            # wherever plan is run from
            p = m4_project()
            rel_cfg = m4_config(["../recs_rel"], "relative.json")
            os.makedirs(os.path.join(m4dir, "recs_rel"), exist_ok=True)
            # two levels down, so "../recs_rel" from here is another folder
            elsewhere = os.path.join(m4dir, "elsewhere", "deeper")
            os.makedirs(elsewhere, exist_ok=True)
            rc, text = run_py(PLAN, ["--config", rel_cfg, "--out", p["out"],
                                     "--run-id", "r-rel"],
                              m4_map({os.path.join(m4dir, "recs_rel"):
                                      "vol-test-R3"}), cwd=elsewhere)
            got = os.path.exists(os.path.join(m4dir, "recs_rel", "r-rel",
                                              "files.csv"))
            return (rc == 0 and got and os.listdir(elsewhere) == []
                    and os.listdir(os.path.dirname(elsewhere)) == ["deeper"],
                    "rc %s, written %s; %s" % (rc, got, text.strip()[-100:]))
        record("M4", "a relative record folder is read from the config's "
               "folder", m4_relative_records)

        def m4_records_other_letter():
            # Windows: a record folder reached through another drive letter:
            # written, read back and checked there. The letter comes from
            # CRATEDIGGER_TEST_SECOND_LETTER and must be a subst letter over a
            # folder on the suite's own disk, so no real drive is written.
            # realpath resolves a subst letter to its folder, so this does not
            # reach relative_to's other-drive branch; test_volumes covers that
            # with a letter no drive has.
            if os.name != "nt":
                raise Skip("Windows only: drive letters")
            letter = os.environ.get(SECOND_LETTER_ENV, "").strip()
            letter = letter.rstrip("\\/").upper()
            if not letter:
                raise Skip("set %s to a letter made with subst over a folder "
                           "on this disk" % SECOND_LETTER_ENV)
            if not re.match(r"^[A-Z]:$", letter):
                return False, "%s=%r is not a drive letter such as X:" % (
                    SECOND_LETTER_ENV, letter)
            target = subst_target(letter)
            home = os.path.splitdrive(m4dir)[0].upper()
            if target is None:
                return False, ("%s is not a subst letter; this check writes "
                               "there, so it runs only on one" % letter)
            if os.path.splitdrive(target)[0].upper() != home:
                return False, ("%s stands for %s, which isn't on %s, the "
                               "suite's own disk" % (letter, target, home))
            if letter == home:
                return False, "the output folder is already on %s" % letter
            p = m4_project()
            rec = tempfile.mkdtemp(prefix="cd_records_", dir=letter + "\\")
            try:
                cfg = m4_config([os.path.join(m4dir, "recs1"), rec],
                                "letter.json")
                mp = m4_map({rec: "vol-test-R4"})
                rc, text = plan_run("r-letter", cfg, mapping=mp)
                folder = os.path.join(p["out"], "plan", "r-letter")
                rc2, check = run_py(PLAN, ["--check", folder], mp)
                same = []
                for name in ("files.csv", "plan.json", "SHA256SUMS.txt"):
                    there = os.path.join(rec, "r-letter", name)
                    same.append(os.path.exists(there)
                                and sha256(there) == sha256(
                                    os.path.join(folder, name)))
                return (rc == 0 and rc2 == 0 and all(same)
                        and "verified" in text,
                        "%s -> %s (realpath %s); plan rc %s, check rc %s, "
                        "copies %s: %s" % (
                            letter, target, os.path.realpath(rec), rc, rc2,
                            same, (check if rc == 0 else text).strip()[-120:]))
            finally:
                shutil.rmtree(rec, ignore_errors=True)
        record("M4", "a record folder reached through another drive letter",
               m4_records_other_letter)

        def m4_record_damaged():
            # a record copy that changes after it was written fails --check,
            # whichever copy the check is run on
            rc, _, folder, _ = main_plan()
            rc0, t0 = run_py(PLAN, ["--check", folder], m4_map())
            bad = os.path.join(m4dir, "recs2", "r1", "copies.csv")
            with open(bad, "ab") as fh:
                fh.write(b"x")
            rc1, t1 = run_py(PLAN, ["--check", os.path.dirname(bad)],
                             m4_map())
            rc2, t2 = run_py(PLAN, ["--check", folder], m4_map())
            named = [ln for ln in t2.splitlines() if ln.startswith("FAIL")]
            return (rc0 == 0 and rc1 != 0 and "copies.csv changed" in t1
                    and rc2 != 0 and len(named) == 1
                    and "recs2" in named[0],
                    "before rc %s; damaged copy rc %s; working copy rc %s: "
                    "%s" % (rc0, rc1, rc2, named))
        record("M4", "a damaged record copy fails the check",
               m4_record_damaged)

        def m4_tags_disagree():
            sys.path.insert(0, PKG)
            import plan as P
            rel = {"tracks": [{"path": "a"}, {"path": "b"}],
                   "folder_hints": {"year": 1999}}
            mixed = {"a": {"tags": {"ARTIST": "X", "ALBUM": "Al"}},
                     "b": {"tags": {"ARTIST": "Y", "ALBUM": "Al"}}}
            part = {"a": {"tags": {"ALBUM_ARTIST": "X", "ALBUM": "Al",
                                   "DATE": "2001"}},
                    "b": {"tags": {"ALBUM": "Al", "DATE": "2002"}}}
            v1, _ = P.album_values(rel, mixed)
            v2, s2 = P.album_values(rel, part)
            return ("album_artist" not in v1 and v1.get("album") == "Al"
                    and "album_artist" not in v2
                    and v2.get("year") == 1999
                    and s2.get("year") == "folder name",
                    "%s | %s" % (v1, v2))
        record("M4", "tags that disagree are not used to place an album",
               m4_tags_disagree)

        def m4_sidecars():
            # the kept copy's sidecars go with it; in a copy not kept, the
            # same cover is a duplicate of the kept one and the notes that
            # differ are skipped with a reason
            rc, _, _, sh = main_plan()
            wrong, seen = [], 0
            for (cover_ref, notes_ref), track_ref in zip(
                    cases["1"]["info"]["sidecars"],
                    [cases["1"]["files"][0], cases["2"]["files"][0],
                     cases["3"]["files"][0]]):
                kept = by_src(sh, *track_ref).get("status") == "copy"
                cov, nfo = by_src(sh, *cover_ref), by_src(sh, *notes_ref)
                seen += 1
                if kept:
                    if (cov.get("status"), nfo.get("status")) != ("copy",
                                                                  "copy"):
                        wrong.append(("kept", cov.get("status"),
                                      nfo.get("status")))
                elif not (cov.get("status") == "duplicate"
                          and cov.get("keeper_dest_path", "").endswith(
                              "/folder.jpg")
                          and nfo.get("status") == "skipped"
                          and "not kept" in nfo.get("reason", "")):
                    wrong.append(("not kept", cov.get("status"),
                                  nfo.get("status")))
            return seen == 3 and not wrong, "wrong: %s" % wrong
        record("M4", "a copy not kept: same cover a duplicate, notes skipped",
               m4_sidecars)

        def m4_write_once():
            # a run ID already used in one record folder is refused before
            # anything is written anywhere
            sys.path.insert(0, PKG)
            import plan as P
            p = m4_project()
            os.makedirs(os.path.join(m4dir, "recs2", "r-used"))
            rc, text = plan_run("r-used")
            partial = [os.path.exists(x) for x in (
                os.path.join(p["out"], "plan", "r-used"),
                os.path.join(m4dir, "recs1", "r-used"))]
            try:
                P.write_run(os.path.join(m4dir, "recs2", "r-used"), [])
                direct = "wrote"
            except SystemExit as e:
                direct = str(e)
            return (rc != 0 and "written once" in text and not any(partial)
                    and "written once" in direct,
                    "rc %s, partial %s, direct %s" % (rc, partial, direct))
        record("M4", "a used run ID is refused before anything is written",
               m4_write_once)

        def m4_check_catches():
            # a plan with a row missing, or a duplicate pointing at the wrong
            # place, fails --check even when its checksums are regenerated
            rc, _, folder, _ = main_plan()
            fails = {}
            for name, col, fn in (
                    ("files.csv", None, lambda rows: rows[1:]),
                    ("duplicates.csv", "keeper_dest_path",
                     lambda rows: [dict(r, keeper_dest_path="elsewhere")
                                   for r in rows])):
                bad = os.path.join(m4dir, "bad_" + name.split(".")[0], "r1")
                if os.path.exists(bad):
                    shutil.rmtree(os.path.dirname(bad))
                shutil.copytree(folder, bad)
                path = os.path.join(bad, name)
                with open(path, encoding="utf-8-sig", newline="") as fh:
                    rd = csv.DictReader(fh)
                    cols, rows = rd.fieldnames, list(rd)
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=cols)
                    w.writeheader()
                    w.writerows(fn(rows))
                with open(os.path.join(bad, "SHA256SUMS.txt"), "w") as fh:
                    for n in ("volumes.csv", "files.csv", "copies.csv",
                              "duplicates.csv", "plan.json"):
                        fh.write("%s  %s\n" % (sha256(os.path.join(bad, n)),
                                               n))
                rcb, text = run_py(PLAN, ["--check", bad], m4_map())
                fails[name] = (rcb, [ln[6:60] for ln in text.splitlines()
                                     if ln.startswith("FAIL")])
            f_rc, f_lines = fails["files.csv"]
            d_rc, d_lines = fails["duplicates.csv"]
            return (f_rc != 0 and any("exactly once" in x for x in f_lines)
                    and d_rc != 0 and any("keeper that is copied" in x
                                          for x in d_lines), str(fails))
        record("M4", "--check catches a missing row and a wrong keeper",
               m4_check_catches)

        def m4_space():
            saved = os.environ.get("CRATEDIGGER_TEST_FREE_BYTES")
            os.environ["CRATEDIGGER_TEST_FREE_BYTES"] = "1000"
            try:
                rc, text = plan_run("r-full")
                folder = os.path.join(m4_project()["out"], "plan", "r-full")
                rc2, check = run_py(PLAN, ["--check", folder], m4_map())
            finally:
                if saved is None:
                    os.environ.pop("CRATEDIGGER_TEST_FREE_BYTES", None)
                else:
                    os.environ["CRATEDIGGER_TEST_FREE_BYTES"] = saved
            j = sheets(folder).get("plan", {})
            why = " ".join(j.get("not_executable_because", []))
            return (rc == 0 and j.get("executable") is False
                    and "does not fit" in why and rc2 != 0
                    and "FAIL  it fits" in check,
                    "%s; check rc %s" % (why[:100], rc2))
        record("M4", "a plan that does not fit the NAS is not executable",
               m4_space)

        def m4_record_drives():
            p = m4_project()
            one = m4_config([os.path.join(m4dir, "recs1", "a"),
                             os.path.join(m4dir, "recs1", "b")], "one.json")
            rc1, t1 = plan_run("r-one", one)
            nas_only = m4_config([os.path.join(m4dir, "nas", "records")],
                                 "nas.json")
            rc2, t2 = plan_run("r-nas", nas_only)
            j2 = sheets(os.path.join(p["out"], "plan", "r-nas")).get(
                "plan", {})
            return (rc1 == 0 and "on 1 drive" in t1 and rc2 == 0
                    and j2.get("executable") is False
                    and any("other than the destination" in b for b in
                            j2.get("not_executable_because", [])),
                    "%s | %s" % (t1.strip()[-60:], t2.strip()[-100:]))
        record("M4", "two record folders on one drive count once",
               m4_record_drives)

        def m4_record_refused():
            p = m4_project()
            src = m4_config([os.path.join(drive["A"], "records")],
                            "src.json")
            rc1, t1 = plan_run("r-src", src)
            inside = m4_config([os.path.join(p["out"], "records")],
                               "inside.json")
            rc2, t2 = plan_run("r-inside", inside)
            made = [os.path.exists(os.path.join(p["out"], "plan", r))
                    for r in ("r-src", "r-inside")]
            return (rc1 != 0 and "refusing record folder" in t1
                    and rc2 != 0 and "disposable" in t2 and not any(made)
                    and not os.path.exists(os.path.join(drive["A"],
                                                        "records")),
                    "%s | %s" % (t1.strip()[-80:], t2.strip()[-60:]))
        record("M4", "a record folder on a source or in output is refused",
               m4_record_refused)

        def m4_checksums_needed():
            # audio-only checksums: sidecars to copy have none, so the plan
            # is written for review but cannot be executed
            p = m4_project()
            proj2 = os.path.join(m4dir, "project2")
            out2 = os.path.join(proj2, "output")
            os.makedirs(out2, exist_ok=True)
            rc0, _ = m4_vol_dirs(out2, all_files=False)
            cfg2 = m4_config([os.path.join(m4dir, "recs1")], proj=proj2)
            rc, text = run_py(PLAN, ["--config", cfg2, "--out", out2,
                                     "--run-id", "r-audio"],
                              m4_map({proj2: "vol-test-W2"}))
            j = sheets(os.path.join(out2, "plan", "r-audio")).get("plan", {})
            why = " ".join(j.get("not_executable_because", []))
            rc2, check = run_py(PLAN, ["--check", os.path.join(
                out2, "plan", "r-audio")], m4_map({proj2: "vol-test-W2"}))
            return (rc0 == 0 and rc == 0 and j.get("executable") is False
                    and "--all" in why and rc2 != 0,
                    "%s; check rc %s" % (why[:120], rc2))
        record("M4", "not executable until every copy has a checksum",
               m4_checksums_needed)

        def m4_decisions():
            p = m4_project()
            rc, _, _, sh = main_plan()
            lib = json.load(open(os.path.join(p["out"], "library.json"),
                                 encoding="utf-8"))
            ra = release_of(lib, cases["10"]["files"][0])
            c = cluster_with(lib, ra["release_id"])
            bonus = cases["10"]["files"][-1]
            default = by_src(sh, *bonus)
            a1 = by_src(sh, *cases["10"]["files"][0])
            dec = os.path.join(p["out"], "duplicates_decisions.csv")
            with open(dec, "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["cluster", "rung", "release_id", "volume_id",
                            "path", "choice", "decided_by", "keeper_reason"])
                for rid in c["releases"]:
                    w.writerow([c["id"], c["rung"], rid, "", "",
                                "keep" if rid == ra["release_id"] else
                                "other", "you", ""])
                w.writerow(["rc-gone", 1, "rel-gone", "", "", "keep", "you",
                            ""])
                # a keeper that is not in Album One's cluster any more
                one = cluster_with(lib, release_of(
                    lib, cases["1"]["files"][0])["release_id"])
                w.writerow([one["id"], one["rung"], ra["release_id"], "",
                            "", "keep", "you", ""])
            try:
                rc2, text = plan_run("r-dec")
            finally:
                os.remove(dec)
            sh2 = sheets(os.path.join(p["out"], "plan", "r-dec"))
            mine = by_src(sh2, *bonus)
            b1 = by_src(sh2, *cases["10"]["files"][1])
            stale = sh2.get("plan", {}).get("decisions", {}).get("stale", [])
            return (default.get("status") == "copy"
                    and a1.get("status") == "duplicate"
                    and rc2 == 0 and mine.get("status") == "copy"
                    and b1.get("status") == "duplicate"
                    and b1.get("keeper_volume_id") == vid["A"]
                    and sorted(s["cluster"] for s in stale)
                    == sorted(["rc-gone", one["id"]])
                    and any("left this cluster" in s["why"] for s in stale),
                    "default: bonus %s, A %s; keeping A: bonus %s, B %s "
                    "of %s; stale %s" % (
                        default.get("status"), a1.get("status"),
                        mine.get("status"), b1.get("status"),
                        b1.get("keeper_volume_id"), stale))
        record("M4", "a decision changes the keeper; stale ones are listed",
               m4_decisions)

        def m4_sources_untouched():
            m4_project()
            main_plan()
            after = {k: snapshot(drive[k]) for k in "AB"}
            return after == m4["before"], "changed: %s" % [
                k for k in "AB" if after[k] != m4["before"][k]]
        record("M4", "planning never touches a source drive",
               m4_sources_untouched)
        # ===================== M6: copy, verify, retire-check (guard.py,
        # copier.py, verify.py, retire.py). Its own NAS, backup and record
        # folders, and its own plan, so nothing M4's checks did leaks in.
        m6dir = os.path.join(work, "m6")
        nas6 = os.path.join(m6dir, "nas")
        usb6 = os.path.join(m6dir, "usb")
        recs6 = os.path.join(m6dir, "recs")
        nas7 = os.path.join(m6dir, "nas7")      # faults are tried here
        m6 = {}

        def m6_map(extra=None):
            m = m4_map()
            m.update({nas6: "vol-test-N6", usb6: "vol-test-U6",
                      recs6: "vol-test-R6", nas7: "vol-test-N7"})
            m.update(extra or {})
            return m

        def m6_config(name="m6.json", backup=False, layout=None):
            cfg = {"mode": "library", "output": "output", "volumes": [
                {"id": vid["A"], "alias": "laptop", "role": "source"},
                {"id": vid["B"], "alias": "tower", "role": "source"},
                {"id": "vol-test-N6", "alias": "nas", "role": "primary",
                 "last_mount": nas6}], "records": [recs6]}
            if backup:
                cfg["volumes"].append(
                    {"id": "vol-test-U6", "alias": "nas-usb",
                     "role": "backup", "replica_of": "nas",
                     "last_mount": usb6})
            if layout:
                cfg["layout"] = layout
            path = os.path.join(m4_project()["proj"], name)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=1)
            return path

        def m6_project():
            if not m6:
                p = m4_project()
                for d in (nas6, recs6):
                    os.makedirs(d, exist_ok=True)
                cfg = m6_config()
                rc, text = run_py(PLAN, ["--config", cfg, "--out", p["out"],
                                         "--run-id", "c1"], m6_map())
                folder = os.path.join(p["out"], "plan", "c1")
                m6.update(cfg=cfg, out=p["out"], folder=folder,
                          planned=(rc, text), sheets=sheets(folder))
            return m6

        def copy_run(extra=(), cfg=None, env=None):
            p = m6_project()
            return run_py(COPIER, ["--config", cfg or p["cfg"], "--out",
                                   p["out"], "--plan", "c1"] + list(extra),
                          m6_map(), env_extra=env)

        def tree_files(root, skip_own=True):
            got = {}
            for d, subs, fs in os.walk(root):
                if skip_own:
                    subs[:] = [x for x in subs if x != ".cratedigger"]
                for f in fs:
                    full = os.path.join(d, f)
                    got[os.path.relpath(full, root).replace("\\", "/")] = \
                        full
            return got

        def ledger_of(root):
            path = os.path.join(root, ".cratedigger", "ledger.csv")
            last, n = {}, 0
            if os.path.exists(path):
                with open(path, encoding="utf-8-sig", newline="") as fh:
                    for row in csv.DictReader(fh):
                        last[row["path"]] = row
                        n += 1
            return last, n

        def with_map(mapping, fn):
            saved = os.environ.get("CRATEDIGGER_VOLUME_MAP")
            os.environ["CRATEDIGGER_VOLUME_MAP"] = json.dumps(mapping)
            try:
                return fn()
            finally:
                if saved is None:
                    os.environ.pop("CRATEDIGGER_VOLUME_MAP", None)
                else:
                    os.environ["CRATEDIGGER_VOLUME_MAP"] = saved

        def m6_guard():
            sys.path.insert(0, PKG)
            import guard as G
            m6_project()
            vols = json.load(open(m6["cfg"], encoding="utf-8"))["volumes"]
            twin = vols + [{"id": "vol-test-N6", "alias": "nas-usb",
                            "role": "backup", "replica_of": "nas"}]
            cases_ = {
                "source": (os.path.join(drive["A"], "x.flac"), vols, False),
                "unregistered": (os.path.join(recs6, "x"), vols, False),
                "own dir, music": (os.path.join(
                    nas6, ".cratedigger", "x.flac"), vols, False),
                "music, own": (os.path.join(nas6, "x.flac"), vols, True),
                "volume root": (nas6, vols, False),
                "escapes by ..": (os.path.join(nas6, "..", "recs", "x"),
                                  vols, False),
                "id shared with a backup": (os.path.join(nas6, "x.flac"),
                                            twin, False),
                "a .cdpart name": (os.path.join(nas6, "x.cdpart"), vols,
                                   False)}

            def go():
                got = {}
                for k, (pth, vs, own) in cases_.items():
                    try:
                        G.writable(pth, vs, own=own)
                        got[k] = "allowed"
                    except G.Refused:
                        got[k] = "refused"
                ok_music = G.writable(os.path.join(nas6, "A", "x.flac"),
                                      vols)["volume_id"]
                ok_own = G.writable(os.path.join(nas6, ".cratedigger",
                                                 "ledger.csv"), vols,
                                    own=True)["volume_id"]
                return got, ok_music, ok_own
            got, ok_music, ok_own = with_map(m6_map(), go)
            try:
                G.remove_own_temp(os.path.join(m6dir, "keep.flac"))
                deleted = "allowed"
            except G.Refused:
                deleted = "refused"
            a, b = os.path.join(m6dir, "p.cdpart"), os.path.join(m6dir, "p")
            for f, data in ((a, b"new"), (b, b"old")):
                with open(f, "wb") as fh:
                    fh.write(data)
            try:
                G.place(a, b)
                placed = "replaced"
            except FileExistsError:
                placed = "refused"
            kept = open(b, "rb").read() == b"old" and os.path.exists(a)
            for f in (a, b):
                os.remove(f)
            ok = (set(got.values()) == {"refused"}
                  and ok_music == ok_own == "vol-test-N6"
                  and deleted == "refused" and placed == "refused" and kept)
            return ok, "%s; delete %s; place over a file %s" % (
                {k: v for k, v in got.items() if v != "refused"} or
                "all refused", deleted, placed)
        record("M6", "guard: only copy volumes, never .cratedigger for "
               "music, never overwrite", m6_guard)

        def m6_guard_quarantine():
            sys.path.insert(0, PKG)
            import guard as G
            qv = os.path.join(m6dir, "qvol")
            os.makedirs(os.path.join(qv, "Artist"), exist_ok=True)
            f = os.path.join(qv, "Artist", "01.flac")
            with open(f, "wb") as fh:
                fh.write(b"damaged")
            vols = [{"id": "vol-test-Q", "alias": "q", "role": "primary"},
                    {"id": vid["A"], "alias": "laptop", "role": "source"}]
            mp = m6_map({qv: "vol-test-Q"})
            src_file = os.path.join(drive["A"], cases["1"]["files"][0][1])

            def go():
                got = {}
                moved = G.quarantine(f, "rq1", vols)
                got["moved"] = (moved == os.path.join(
                    qv, ".cratedigger", "quarantine", "rq1", "Artist",
                    "01.flac") and not os.path.exists(f)
                    and open(moved, "rb").read() == b"damaged")
                with open(f, "wb") as fh:
                    fh.write(b"again")
                for k, fn in (
                        ("over an existing one",
                         lambda: G.quarantine(f, "rq1", vols)),
                        ("from a source", lambda: G.quarantine(
                            src_file, "rq2", vols)),
                        ("a bad run id",
                         lambda: G.quarantine(f, "../x", vols))):
                    try:
                        fn()
                        got[k] = "allowed"
                    except G.Refused:
                        got[k] = "refused"
                got["kept"] = open(f, "rb").read() == b"again" and \
                    open(moved, "rb").read() == b"damaged"
                return got
            got = with_map(mp, go)
            ok = (got["moved"] and got["kept"] and all(
                v == "refused" for k, v in got.items()
                if k not in ("moved", "kept")))
            return ok, str(got)
        record("M6", "quarantine: a rename on the volume, never over a "
               "file", m6_guard_quarantine)

        def m6_no_deletes():
            # every delete or replace in the package, against an allow-list
            pat = re.compile(r"\bos\.(remove|unlink|rmdir|removedirs|"
                             r"replace|rename)\(|shutil\.(rmtree|move)\(|"
                             r"\.unlink\(")
            allowed = {("cli.py", "rmtree"): 1, ("cli.py", "remove"): 1,
                       ("rowstore.py", "replace"): 2,
                       ("tags.py", "replace"): 1,
                       ("plan.py", "rename"): 1,
                       ("guard.py", "rename"): 3,
                       ("guard.py", "remove"): 1}
            found = {}
            for fn in sorted(os.listdir(PKG)):
                if not fn.endswith(".py"):
                    continue
                with open(os.path.join(PKG, fn), encoding="utf-8") as fh:
                    for line in fh:
                        code = line.split("#", 1)[0]
                        for m in pat.finditer(code):
                            name = m.group(1) or m.group(2) or "unlink"
                            found[(fn, name)] = found.get((fn, name), 0) + 1
            extra = {k: v for k, v in found.items()
                     if v > allowed.get(k, 0)}
            return not extra, "outside the allow-list: %s" % extra
        record("M6", "no delete, rename or replace outside the allow-list",
               m6_no_deletes)

        def m6_marker():
            sys.path.insert(0, PKG)
            import volumes as V
            share = os.path.join(m6dir, "share")
            os.makedirs(share, exist_ok=True)
            sub_ = os.path.join(share, "Music")
            os.makedirs(sub_, exist_ok=True)
            bk = os.path.join(m6dir, "bkshare")
            os.makedirs(bk, exist_ok=True)
            cfg_bk = os.path.join(m6dir, "bk.json")
            with open(cfg_bk, "w") as fh:
                json.dump({"volumes": [{"id": "vol-test-BK", "alias": "bk",
                                        "role": "backup",
                                        "replica_of": "nas",
                                        "last_mount": os.path.join(
                                            m6dir, "last-seen-elsewhere")}]},
                          fh)
            mp = m6_map({share: {"remote": True},
                         bk: {"remote": True, "volume_id": "vol-test-BK"}})
            r0, t0 = run_py(GUARD, ["mark", share], mp)
            dry = os.listdir(share) == ["Music"]
            r1, t1 = run_py(GUARD, ["mark", share, "--execute"], mp)
            got, err = V.read_marker(share)
            r2, t2 = run_py(GUARD, ["mark", share, "--execute"], mp)
            r3, t3 = run_py(GUARD, ["mark", drive["A"], "--execute"], mp)
            r4, t4 = run_py(GUARD, ["mark", sub_, "--execute"], mp)
            r5, t5 = run_py(GUARD, ["mark", bk, "--execute", "--config",
                                    cfg_bk], mp)
            left = [f for f in tree_files(share, skip_own=False)
                    if f.endswith(".cdpart")]
            ok = (r0 == 0 and dry and "would write" in t0 and r1 == 0
                  and got and got.startswith("vol-mark-") and got in t1
                  and r2 != 0 and "never replaced" in t2
                  and r3 != 0 and "local drive" in t3
                  and r4 != 0 and "root" in t4
                  and r5 != 0 and "backup" in t5
                  and not os.path.exists(os.path.join(bk, ".cratedigger"))
                  and not os.path.exists(os.path.join(drive["A"],
                                                      ".cratedigger"))
                  and not left)
            return ok, "marker %s (%s); exits %s %s %s %s %s %s" % (
                got, err, r0, r1, r2, r3, r4, r5)
        record("M6", "marker: a share is marked once; drives and backups "
               "never", m6_marker)

        def m6_dry_run():
            p = m6_project()
            rc, text = copy_run()
            return (p["planned"][0] == 0 and p["sheets"]["plan"]["executable"]
                    and rc == 0 and "dry run" in text
                    and os.listdir(nas6) == [],
                    "plan rc %s; copy rc %s; nas holds %s; %s" % (
                        p["planned"][0], rc, os.listdir(nas6),
                        text.strip()[-120:]))
        record("M6", "a dry run writes nothing, not even .cratedigger",
               m6_dry_run)

        def m6_stale_layout():
            m6_project()
            other = m6_config("m6-layout.json",
                              layout="{album_artist}/{album}/"
                                     "{original_file}")
            rc, text = copy_run(["--execute"], cfg=other)
            return (rc != 0 and "layout" in text and os.listdir(nas6) == [],
                    "rc %s: %s" % (rc, text.strip()[-120:]))
        record("M6", "a changed layout makes the plan stale: refused",
               m6_stale_layout)

        def m6_stale_inputs():
            # a changed catalogue, census or plan sheet: refused, nothing
            # written
            p = m6_project()
            got = {}
            for name, path in (
                    ("catalogue", os.path.join(p["out"], "library.json")),
                    ("census", os.path.join(p["out"], "volumes", vid["B"],
                                            "census.jsonl")),
                    ("copies.csv", os.path.join(p["folder"],
                                                "copies.csv"))):
                saved = open(path, "rb").read()
                with open(path, "ab") as fh:
                    fh.write(b"\n")
                try:
                    got[name] = copy_run(["--execute"])
                finally:
                    with open(path, "wb") as fh:
                        fh.write(saved)
            ok = (got["catalogue"][0] != 0 and "has changed" in
                  got["catalogue"][1] and got["census"][0] != 0
                  and "census.jsonl has changed" in got["census"][1]
                  and got["copies.csv"][0] != 0
                  and "does not match" in got["copies.csv"][1]
                  and os.listdir(nas6) == [])
            return ok, "; ".join("%s rc %s" % (k, v[0])
                                 for k, v in got.items())
        record("M6", "a changed input or plan sheet: refused", m6_stale_inputs)

        def m6_record_first():
            sys.path.insert(0, PKG)
            import plan as P
            m6_project()
            for k in "AB":
                messy.set_readonly(drive[k])
            rc, text = copy_run(["--execute"],
                                env={"CRATEDIGGER_TEST_COPY_CRASH":
                                     "record"})
            rec = os.path.join(nas6, ".cratedigger", "records", "c1")
            music = tree_files(nas6)
            probs = P.verify_run(rec) if os.path.isdir(rec) else ["missing"]
            return (rc == 9 and not probs and music == {},
                    "rc %s; record %s; music %s" % (rc, probs or "verified",
                                                    sorted(music)[:3]))
        record("M6", "the record is on the NAS before any music",
               m6_record_first)

        def m6_killed():
            p = m6_project()
            rows = p["sheets"]["copies"]
            want = {r["dest_path"]: r["sha256"] for r in rows}
            # a different file already where the plan puts one
            m6["clash"] = clash = rows[-1]["dest_path"]
            cpath = os.path.join(nas6, *clash.split("/"))
            os.makedirs(os.path.dirname(cpath), exist_ok=True)
            with open(cpath, "wb") as fh:
                fh.write(b"not the planned file")
            rc, text = copy_run(["--execute"],
                                env={"CRATEDIGGER_TEST_COPY_CRASH": "mid:3"})
            files = tree_files(nas6)
            parts = [f for f in files if f.endswith(".cdpart")]
            wrong = [f for f in files if not f.endswith(".cdpart")
                     and f != clash and sha256(files[f]) != want.get(f)]
            whole = [f for f in files if f in want and f != clash]
            return (rc == 9 and len(parts) == 1 and not wrong
                    and len(whole) == 3,
                    "rc %s; %d whole, partial %s, wrong %s" % (
                        rc, len(whole), parts, wrong))
        record("M6", "a copy killed midway leaves only a .cdpart",
               m6_killed)

        def m6_placed_crash():
            m6_project()
            before, _ = ledger_of(nas6)
            rc, text = copy_run(["--execute"],
                                env={"CRATEDIGGER_TEST_COPY_CRASH":
                                     "placed:2"})
            after, _ = ledger_of(nas6)
            files = tree_files(nas6)
            unledgered = [f for f in files if f not in after
                          and f != m6["clash"]]
            m6["unledgered"] = unledgered
            return (rc == 9 and len(unledgered) == 1
                    and not any(f.endswith(".cdpart") for f in files),
                    "rc %s; placed but not in the ledger: %s" % (
                        rc, unledgered))
        record("M6", "a crash after placing, before the ledger row",
               m6_placed_crash)

        def m6_resume():
            p = m6_project()
            rc, text = copy_run(["--execute"])
            rows = p["sheets"]["copies"]
            files = tree_files(nas6)
            last, n = ledger_of(nas6)
            clash = m6["clash"]
            kept = open(os.path.join(nas6, *clash.split("/")),
                        "rb").read() == b"not the planned file"
            good = [r for r in rows if r["dest_path"] != clash
                    and r["dest_path"] in files
                    and sha256(files[r["dest_path"]]) == r["sha256"]
                    and last.get(r["dest_path"], {}).get("sha256")
                    == r["sha256"]]
            return (rc == 1 and kept and "refused" in text
                    and len(good) == len(rows) - 1
                    and not any(f.endswith(".cdpart") for f in files)
                    and m6["unledgered"][0] in last
                    and "already there 1" in text,
                    "rc %s; %d of %d good; different file kept %s; %s" % (
                        rc, len(good), len(rows) - 1, kept,
                        text.strip()[-200:]))
        record("M6", "resume: finishes, refuses the different file",
               m6_resume)

        def m6_backup_later():
            # the owner moves the different file aside; the backup is
            # registered after planning, and the copy still finishes
            p = m6_project()
            clash = os.path.join(nas6, *m6["clash"].split("/"))
            os.rename(clash, os.path.join(m6dir, "moved-aside"))
            cfg = m6_config("m6-backup.json", backup=True)
            m6["cfg_b"] = cfg
            rc, text = copy_run(["--execute"], cfg=cfg)
            last, n = ledger_of(nas6)
            rows = p["sheets"]["copies"]
            ok_rows = all(last.get(r["dest_path"], {}).get("sha256")
                          == r["sha256"] for r in rows)
            rc2, again = copy_run(["--execute"], cfg=cfg)
            return (rc == 0 and ok_rows and rc2 == 0
                    and "0 to do" in again and n == len(rows),
                    "rc %s, again %s; ledger rows %d of %d; %s" % (
                        rc, rc2, n, len(rows), text.strip()[-100:]))
        record("M6", "a backup registered later; a finished copy is a "
               "no-op", m6_backup_later)

        def m6_case16():
            m6_project()
            for k in "AB":
                messy.clear_readonly(drive[k])
            after = {k: snapshot(drive[k]) for k in "AB"}
            return (after == m4["before"] and "cfg_b" in m6,
                    "changed: %s" % [k for k in "AB"
                                     if after[k] != m4["before"][k]])
        record("M6", "case 16: a full copy never writes to a source",
               m6_case16)

        def m6_record_places():
            sys.path.insert(0, PKG)
            import plan as P
            p = m6_project()
            mine = open(os.path.join(p["folder"], "SHA256SUMS.txt"),
                        "rb").read()
            places = [os.path.join(nas6, ".cratedigger", "records", "c1"),
                      os.path.join(recs6, "c1")]
            ok = all(not P.verify_run(x) and open(os.path.join(
                x, "SHA256SUMS.txt"), "rb").read() == mine for x in places)
            # with the only other copy damaged, nothing more is copied
            victim = os.path.join(recs6, "c1", "copies.csv")
            saved = open(victim, "rb").read()
            with open(victim, "ab") as fh:
                fh.write(b"x")
            try:
                rc, text = copy_run(["--execute"], cfg=m6.get("cfg_b"))
            finally:
                os.chmod(victim, 0o644)
                with open(victim, "wb") as fh:
                    fh.write(saved)
            return (ok and rc != 0 and "not intact" in text,
                    "copies identical %s; damaged other copy: rc %s, %s" % (
                        ok, rc, text.strip()[-90:]))
        record("M6", "the record is on the NAS and the record drive; "
               "needed intact", m6_record_places)

        # ---- faults, tried on a second destination with its own plan
        alt = {}

        def alt_plan():
            if not alt:
                p = m6_project()
                os.makedirs(nas7, exist_ok=True)
                cfg = json.load(open(m6["cfg"], encoding="utf-8"))
                cfg["volumes"][2] = {"id": "vol-test-N7", "alias": "nas7",
                                     "role": "primary", "last_mount": nas7}
                # a second record folder, on the destination itself
                cfg["records"] = [recs6, os.path.join(nas7, ".cratedigger",
                                                      "extra-records")]
                path = os.path.join(p["out"], os.pardir, "m6-alt.json")
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(cfg, fh, indent=1)
                rc, text = run_py(PLAN, ["--config", path, "--out",
                                         p["out"], "--run-id", "c2"],
                                  m6_map())
                alt.update(cfg=path, planned=(rc, text), sheets=sheets(
                    os.path.join(p["out"], "plan", "c2")))
            return alt

        def alt_copy(env=None):
            a = alt_plan()
            return run_py(COPIER, ["--config", a["cfg"], "--out", m6["out"],
                                   "--plan", "c2", "--execute"], m6_map(),
                          env_extra=env)

        def m6_dest_record_not_enough():
            a = alt_plan()
            victim = os.path.join(recs6, "c2", "copies.csv")
            saved = open(victim, "rb").read()
            with open(victim, "ab") as fh:
                fh.write(b"x")
            try:
                rc, text = alt_copy()
            finally:
                with open(victim, "wb") as fh:
                    fh.write(saved)
            music = tree_files(nas7)
            return (a["planned"][0] == 0 and rc != 0 and "not intact" in text
                    and music == {}, "plan rc %s; copy rc %s; %s" % (
                        a["planned"][0], rc, text.strip()[-100:]))
        record("M6", "a record copy on the destination itself doesn't count",
               m6_dest_record_not_enough)

        def m6_bad_write_and_read():
            a = alt_plan()
            rows = a["sheets"]["copies"]
            first = rows[0]["dest_path"]
            rc1, t1 = alt_copy({"CRATEDIGGER_TEST_COPY_CRASH": "writeflip:0"})
            gone1 = not os.path.exists(os.path.join(nas7, *first.split("/")))
            rc2, t2 = alt_copy({"CRATEDIGGER_TEST_COPY_CRASH": "readflip:0"})
            gone2 = not os.path.exists(os.path.join(nas7, *first.split("/")))
            rc3, t3 = alt_copy()
            files = tree_files(nas7)
            good = all(r["dest_path"] in files and sha256(
                files[r["dest_path"]]) == r["sha256"] for r in rows)
            return (rc1 == 1 and "read back differently" in t1 and gone1
                    and rc2 == 1 and "does not match the plan" in t2 and gone2
                    and rc3 == 0 and good
                    and not any(f.endswith(".cdpart") for f in files),
                    "bad write rc %s, bad read rc %s, then rc %s; all good %s"
                    % (rc1, rc2, rc3, good))
        record("M6", "a bad write or a changed source never gets a name",
               m6_bad_write_and_read)

        def m6_leftover_beside_done():
            # a crash between linking the copy into place and removing its
            # temporary name leaves a .cdpart beside a finished file
            a = alt_plan()
            done = os.path.join(nas7, *a["sheets"]["copies"][0][
                "dest_path"].split("/"))
            with open(done + ".cdpart", "wb") as fh:
                fh.write(open(done, "rb").read())
            rc, text = alt_copy()
            return (rc == 0 and "removed 1 temporary" in text
                    and not os.path.exists(done + ".cdpart")
                    and os.path.exists(done),
                    "rc %s: %s" % (rc, text.strip()[-100:]))
        record("M6", "a .cdpart beside a finished file is cleared",
               m6_leftover_beside_done)

        def m6_one_at_a_time():
            sys.path.insert(0, PKG)
            import copier as C
            alt_plan()
            held = C.hold_lock(m6["out"], "vol-test-N7")
            try:
                rc, text = alt_copy()
            finally:
                held.close()
            rc2, text2 = alt_copy()
            return (rc != 0 and "another copy" in text and rc2 == 0,
                    "while locked rc %s; after rc %s" % (rc, rc2))
        record("M6", "a second copy to the same NAS is refused while one "
               "runs", m6_one_at_a_time)

        def m6_check_repair():
            # plan --check reads a repair plan as one, not as a copy plan
            p = m6_project()
            reps = sorted((os.path.getmtime(os.path.join(
                p["out"], "plan", d)), d) for d in os.listdir(
                    os.path.join(p["out"], "plan"))
                if d.startswith("repair-nas-"))
            done = [run_py(PLAN, ["--check", os.path.join(p["out"], "plan",
                                                          d)], m6_map())
                    for _, d in reps]
            return (len(done) >= 3 and all("a repair plan" in t for _, t in
                                           done)
                    and all(rc == 0 for rc, _ in done),
                    "; ".join("rc %s" % rc for rc, _ in done))

        def latest_repair():
            out = m6_project()["out"]
            return sorted((os.path.getmtime(os.path.join(out, "plan", d)), d)
                          for d in os.listdir(os.path.join(out, "plan"))
                          if d.startswith("repair-nas-"))[-1][1]

        def verify_run6(alias, extra=()):
            p = m6_project()
            return run_py(VERIFY, ["--config", m6.get("cfg_b", p["cfg"]),
                                   "--out", p["out"], "--volume", alias]
                          + list(extra), m6_map())

        def retire_run(alias="tower", cfg=None):
            p = m6_project()
            return run_py(RETIRE, ["--config",
                                   cfg or m6.get("cfg_b", p["cfg"]),
                                   "--out", p["out"], "--volume", alias],
                          m6_map())

        def m6_retire_unverified():
            rc, text = retire_run()
            # a report dated before the copy, saying every file is ok on the
            # NAS and the backup, must not count
            last, _ = ledger_of(nas6)
            vdir = os.path.join(m6["out"], "verify")
            os.makedirs(vdir, exist_ok=True)
            fakes = []
            for v in ("vol-test-N6", "vol-test-U6"):
                f = os.path.join(vdir, "%s-19700101-000001.json" % v)
                with open(f, "w", encoding="utf-8") as fh:
                    json.dump({"format": "cratedigger-verify/1",
                               "volume_id": v, "mode": "full",
                               "started_ts": 1.0,
                               "results": {k: {"status": "ok"}
                                           for k in last}}, fh)
                fakes.append(f)
            try:
                rc2, text2 = retire_run()
            finally:
                for f in fakes:
                    os.remove(f)
            return (rc == 1 and "no." in text and "not verified on nas"
                    in text and rc2 == 1 and "since it was copied" in text2,
                    "rc %s, with an old report rc %s: %s" % (
                        rc, rc2, text.strip()[-120:]))
        record("M6", "retire-check: no before anything is verified",
               m6_retire_unverified)

        def m6_verify_nas():
            rc, text = verify_run6("nas")
            last, _ = ledger_of(nas6)
            reps = sorted(os.listdir(os.path.join(m6["out"], "verify")))
            rep = json.load(open(os.path.join(m6["out"], "verify",
                                              reps[-1]), encoding="utf-8"))
            oks = [k for k, v in rep["results"].items()
                   if v["status"] == "ok"]
            rc2, text2 = retire_run()
            return (rc == 0 and len(oks) == len(last) and rep["mode"] ==
                    "full" and rep["extra"] == [] and rc2 == 1
                    and "not verified on nas-usb" in text2,
                    "verify rc %s, %d of %d ok; retire rc %s: %s" % (
                        rc, len(oks), len(last), rc2, text2.strip()[-120:]))
        record("M6", "verify the NAS: every ledger file ok; backup still "
               "owed", m6_verify_nas)

        def m6_verify_extras():
            stray = os.path.join(nas6, "Fixture Artist", "stray.txt")
            with open(stray, "w") as fh:
                fh.write("not copied by cratedigger")
            part = os.path.join(nas6, "left.flac.cdpart")
            with open(part, "w") as fh:
                fh.write("x")
            try:
                rc, text = verify_run6("nas", ["--quick"])
            finally:
                os.remove(stray)
                os.remove(part)
            return (rc == 0 and "not in the ledger: Fixture Artist/stray.txt"
                    in text and "leftover temporary file" in text,
                    "rc %s: %s" % (rc, text.strip()[-160:]))
        record("M6", "verify lists files not in the ledger", m6_verify_extras)

        def m6_quick_backup():
            # the NAS's backup job, simulated: a copy of the share
            if not os.path.exists(usb6):
                shutil.copytree(nas6, usb6)
            rc, text = verify_run6("nas-usb", ["--quick"])
            rc2, text2 = retire_run()
            return (rc == 0 and "against nas's ledger" in text
                    and rc2 == 1 and "not verified on nas-usb" in text2,
                    "quick rc %s; retire rc %s: %s" % (
                        rc, rc2, text2.strip()[-100:]))
        record("M6", "a quick verify of the backup never counts",
               m6_quick_backup)

        def m6_retire_yes():
            rc, text = verify_run6("nas-usb")
            rc2, text2 = retire_run()
            sheet = [ln for ln in text2.splitlines()
                     if ln.startswith("to-do sheet: ")]
            todo = []
            if sheet:
                with open(sheet[0][13:], encoding="utf-8-sig",
                          newline="") as fh:
                    todo = list(csv.DictReader(fh))
            statuses = {t["status"] for t in todo}
            acc = os.path.join(m6["out"], "retire_acceptance.csv")
            with open(acc, "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(todo[0]) if todo
                                   else ["volume_id", "path", "reason"])
                w.writeheader()
                for t in todo:
                    w.writerow(dict(t, reason="checked by hand: not wanted"))
            rc3, text3 = retire_run()
            return (rc == 0 and rc2 == 1 and todo
                    and statuses == {"skipped"} and rc3 == 0
                    and "yes" in text3,
                    "backup rc %s; before acceptance rc %s %s; after rc %s:"
                    " %s" % (rc, rc2, sorted(statuses), rc3,
                             text3.strip()[-120:]))
        record("M6", "retire-check: yes once both are verified and skips "
               "accepted", m6_retire_yes)

        def m6_retire_strict():
            rc1, t1 = retire_run(cfg=m6["cfg"])          # no backup in it
            lpath = os.path.join(nas6, ".cratedigger", "ledger.csv")
            last, _ = ledger_of(nas6)
            row = next(r for r in last.values()
                       if r["source_volume_id"] == vid["B"])
            cols = list(row)

            def append(r):
                with open(lpath, "a", encoding="utf-8", newline="") as fh:
                    csv.DictWriter(fh, fieldnames=cols,
                                   lineterminator="\r\n").writerow(r)
            append(dict(row, sha256="0" * 64))
            rc2, t2 = retire_run()
            append(row)
            rc3, t3 = retire_run()
            return (rc1 == 1 and "no backup of nas" in t1 and rc2 == 1
                    and "not copied to nas" in t2 and rc3 == 0,
                    "no backup rc %s; other checksum rc %s; restored rc %s"
                    % (rc1, rc2, rc3))
        record("M6", "retire-check: no without a backup, or when the ledger "
               "differs", m6_retire_strict)

        def m6_drive_changed():
            extra = os.path.join(drive["B"], "Music", "added later.flac")
            shutil.copyfile(files("1")[0], extra)
            try:
                rc, text = retire_run()
            finally:
                os.remove(extra)
            rc2, text2 = retire_run()
            return (rc == 1 and "not in the census" in text and rc2 == 0,
                    "with a new file rc %s; without rc %s: %s" % (
                        rc, rc2, text.strip()[-120:]))
        record("M6", "retire-check: no when the drive changed since the "
               "census", m6_drive_changed)

        def m6_case17():
            p = m6_project()
            last, _ = ledger_of(nas6)
            pick = next(r for k, r in sorted(last.items())
                        if r["source_volume_id"] == vid["B"]
                        and k.endswith(".flac")
                        and r["audio_md5_exact"] == "yes")
            m6["victim"] = pick["path"]
            full = os.path.join(nas6, *pick["path"].split("/"))
            messy.corrupt(full)
            m6["damaged_sha"] = sha256(full)
            rc, text = verify_run6("nas")
            rid = latest_repair()
            m6["repair1"] = rid
            rep = sheets(os.path.join(p["out"], "plan", rid))
            row = next((f for f in rep.get("files", [])
                        if f["path"] == pick["path"]), {})
            crow = next((c for c in rep.get("copies", [])
                         if c["dest_path"] == pick["path"]), {})
            rc2, text2 = retire_run()
            return (rc == 1 and "damaged" in text and row.get("status") ==
                    "damaged" and row.get("source_volume_id") == "vol-test-U6"
                    and "nas-usb: matches" in row.get("candidates", "")
                    and rep["plan"]["executable"] is True
                    and row.get("replaces_sha256") == m6["damaged_sha"]
                    and crow.get("replaces_sha256") == m6["damaged_sha"]
                    and row.get("quarantine_path") == ".cratedigger/"
                    "quarantine/%s/%s" % (rid, pick["path"])
                    and "moves to .cratedigger/quarantine" in text
                    and rc2 == 1 and "damaged on nas" in text2,
                    "verify rc %s; repair row %s; retire rc %s" % (
                        rc, {k: row.get(k) for k in ("status",
                                                     "source_volume_id",
                                                     "candidates")}, rc2))
        record("M6", "case 17: verify reports the corrupted copy",
               m6_case17)

        def m6_quarantine_repair():
            # the repair plan, executed: the damaged file goes to
            # quarantine, never deleted, and the backup's copy takes its
            # place; a crash between the two loses nothing
            p = m6_project()
            rid = m6["repair1"]
            rel = m6["victim"]
            full = os.path.join(nas6, *rel.split("/"))
            want = ledger_of(nas6)[0][rel]["sha256"]
            old_ts = float(ledger_of(nas6)[0][rel]["copied_ts"])
            qfile = os.path.join(nas6, ".cratedigger", "quarantine", rid,
                                 *rel.split("/"))
            qlog = os.path.join(nas6, ".cratedigger", "quarantine",
                                rid + ".csv")

            def rcopy(execute=True, env=None):
                return run_py(COPIER, ["--config", m6["cfg_b"], "--out",
                                       p["out"], "--plan", rid]
                              + (["--execute"] if execute else []),
                              m6_map(), env_extra=env)
            r0, t0 = rcopy(execute=False)
            dry_ok = (r0 == 0 and "will be moved, not deleted" in t0
                      and sha256(full) == m6["damaged_sha"]
                      and not os.path.exists(qfile))
            # the damaged file stays on the NAS, so its replacement needs
            # room of its own
            rf, tf = rcopy(env={"CRATEDIGGER_TEST_FREE_BYTES":
                                str(os.path.getsize(full))})
            fit_ok = (rf != 0 and "does not fit" in tf
                      and sha256(full) == m6["damaged_sha"]
                      and not os.path.exists(qfile))
            # a copy that fails its check moves nothing
            rw, tw = rcopy(env={"CRATEDIGGER_TEST_COPY_CRASH": "writeflip:0"})
            flip_ok = (rw == 1 and sha256(full) == m6["damaged_sha"]
                       and not os.path.exists(qfile)
                       and not os.path.exists(full + ".cdpart"))
            r1, t1 = rcopy(env={"CRATEDIGGER_TEST_COPY_CRASH":
                                "quarantined:0"})
            crash_ok = (r1 == 9 and not os.path.exists(full)
                        and os.path.exists(full + ".cdpart")
                        and sha256(qfile) == m6["damaged_sha"]
                        and os.path.exists(qlog))
            r2, t2 = rcopy()
            last, _ = ledger_of(nas6)
            done_ok = (r2 == 0 and sha256(full) == want
                       and not os.path.exists(full + ".cdpart")
                       and sha256(qfile) == m6["damaged_sha"]
                       and float(last[rel]["copied_ts"]) > old_ts
                       and last[rel]["run"] == rid
                       and last[rel]["source_volume_id"] == vid["B"])
            r3, t3 = rcopy()
            again_ok = r3 == 0 and "0 to do" in t3
            with open(qlog, encoding="utf-8-sig", newline="") as fh:
                logged = list(csv.DictReader(fh))
            log_ok = (len(logged) == 1 and logged[0]["path"] == rel
                      and logged[0]["sha256"] == m6["damaged_sha"]
                      and logged[0]["replaced_by_sha256"] == want)
            # verified on the NAS alone is not enough: the backup's last
            # verify was before the repair
            rv, _ = verify_run6("nas")
            rr, tr = retire_run()
            rb, _ = verify_run6("nas-usb")
            ry, ty = retire_run()
            ok = (dry_ok and fit_ok and flip_ok and crash_ok and done_ok
                  and again_ok and log_ok
                  and rv == 0 and rr == 1 and "not verified on nas-usb" in tr
                  and "1 files outstanding" in tr and rb == 0 and ry == 0)
            return ok, ("dry %s, fit %s, flip %s, crash %s, done %s, "
                        "again %s, log %s; verify nas %s, retire %s, verify "
                        "usb %s, retire %s"
                        % (dry_ok, fit_ok, flip_ok, crash_ok, done_ok,
                           again_ok, log_ok, rv, rr, rb, ry))
        record("M6", "repair: the damaged file goes to quarantine, never "
               "deleted", m6_quarantine_repair)

        def m6_quarantine_changed():
            # the file changes after verify measured it: nothing is moved
            p = m6_project()
            rel = m6["victim"]
            full = os.path.join(nas6, *rel.split("/"))
            before = latest_repair()
            middle = os.path.getsize(full) // 2
            messy.corrupt(full, offset=middle)          # in the audio
            rv, tv = verify_run6("nas")
            rid = latest_repair()
            messy.corrupt(full, offset=middle + 64)
            now = sha256(full)
            rc, text = run_py(COPIER, ["--config", m6["cfg_b"], "--out",
                                       p["out"], "--plan", rid, "--execute"],
                              m6_map())
            qdir = os.path.join(nas6, ".cratedigger", "quarantine", rid)
            return (rv == 1 and rid != before and "damaged" in tv
                    and rc == 1 and "changed since verify" in text
                    and sha256(full) == now and not os.path.exists(qdir),
                    "verify rc %s; copy rc %s; unchanged %s; quarantine dir "
                    "%s: %s" % (rv, rc, sha256(full) == now,
                                os.listdir(qdir) if os.path.exists(qdir)
                                else None, text.strip()[-100:]))
        record("M6", "a file changed since verify is never moved",
               m6_quarantine_changed)

        def m6_repair():
            # the owner moves the damaged file out; verify lists it missing,
            # and the repair plan restores it from the backup
            p = m6_project()
            full = os.path.join(nas6, *m6["victim"].split("/"))
            os.rename(full, os.path.join(m6dir, "damaged-aside.flac"))
            on_usb = os.path.join(usb6, *m6["victim"].split("/"))
            messy.corrupt(on_usb, offset=200)
            rc, text = verify_run6("nas")
            recent = sorted((os.path.getmtime(os.path.join(
                p["out"], "plan", d)), d) for d in os.listdir(
                    os.path.join(p["out"], "plan"))
                if d.startswith("repair-nas-"))[-1][1]
            rrow = next((f for f in sheets(os.path.join(
                p["out"], "plan", recent)).get("files", [])
                if f["path"] == m6["victim"]), {})
            plans = sorted((os.path.getmtime(os.path.join(
                p["out"], "plan", d)), d) for d in os.listdir(
                    os.path.join(p["out"], "plan"))
                if d.startswith("repair-nas-"))
            rid = plans[-1][1]
            rc2, text2 = run_py(COPIER, ["--config", m6["cfg_b"], "--out",
                                         p["out"], "--plan", rid,
                                         "--execute"], m6_map())
            back = os.path.exists(full) and \
                sha256(full) == ledger_of(nas6)[0][m6["victim"]]["sha256"]
            rc3, _ = verify_run6("nas")
            if back:
                shutil.copy2(full, on_usb)     # the NAS's backup job
            rc6, _ = verify_run6("nas-usb")
            rc4, text4 = retire_run()
            return (rc == 1 and "missing" in text and rc2 == 0 and back
                    and rrow.get("source_volume_id") == vid["B"]
                    and "nas-usb: differs" in rrow.get("candidates", "")
                    and rc3 == 0 and rc6 == 0 and rc4 == 0,
                    "verify rc %s; repair copy rc %s, restored %s; verify "
                    "rc %s; retire rc %s: %s" % (rc, rc2, back, rc3, rc4,
                                                 (text2 if rc2 else
                                                  text4).strip()[-160:]))
        record("M6", "a missing file is repaired from the backup",
               m6_repair)
        record("M6", "plan --check reads a repair plan as one",
               m6_check_repair)

        def m6_tags_changed():
            sys.path.insert(0, PKG)
            import verify as Vf
            last, _ = ledger_of(nas6)
            rel = m6["victim"]
            full = os.path.join(nas6, *rel.split("/"))
            retag = os.path.join(m6dir, "retag.flac")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", full,
                            "-map", "0", "-c", "copy", "-metadata",
                            "comment=retagged", retag], check=True)
            want = last[rel]
            tags = Vf.check_file(retag, rel, want, "vol-test-N6", False)
            lossy = dict(want, sha256="0" * 64, audio_md5="0" * 32)
            lossy_other = Vf.check_file(retag, rel, dict(
                lossy, audio_md5_exact="no", ffmpeg="ffmpeg 0.1"),
                "vol-test-N6", False)
            exact = Vf.check_file(retag, rel, dict(
                lossy, ffmpeg="ffmpeg 0.1"), "vol-test-N6", False)
            os.remove(retag)
            return (tags["status"] == "tags changed"
                    and lossy_other["status"] == "changed, can't tell"
                    and exact["status"] == "damaged",
                    "%s / %s / %s" % (tags["status"], lossy_other["status"],
                                      exact["status"]))
        record("M6", "tags-only changes and lossy decodes told from damage",
               m6_tags_changed)

        def m6_crafted_paths():
            # a run folder edited by hand, its checksums made again in the
            # working copy and the record folder, naming "../decoy": nothing
            # outside the NAS may be touched, the decoy .cdpart least of all
            sys.path.insert(0, PKG)
            import guard as G
            p = m6_project()
            decoy = os.path.join(m6dir, "decoy.cdpart")
            with open(decoy, "w") as fh:
                fh.write("not cratedigger's")
            src = p["sheets"]["copies"][0]
            evil = dict(src, dest_path="../decoy")
            made = []
            for base in (os.path.join(p["out"], "plan"), recs6):
                d = os.path.join(base, "evil")
                shutil.copytree(p["folder"], d)
                rows = list(p["sheets"]["copies"]) + [evil]
                with open(os.path.join(d, "copies.csv"), "w",
                          encoding="utf-8-sig", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=list(src))
                    w.writeheader()
                    w.writerows(rows)
                meta = json.load(open(os.path.join(d, "plan.json"),
                                      encoding="utf-8"))
                meta["run_id"] = "evil"
                with open(os.path.join(d, "plan.json"), "w",
                          encoding="utf-8") as fh:
                    json.dump(meta, fh, indent=1, sort_keys=True)
                with open(os.path.join(d, "SHA256SUMS.txt"), "w") as fh:
                    for n in ("volumes.csv", "files.csv", "copies.csv",
                              "duplicates.csv", "plan.json"):
                        fh.write("%s  %s\n" % (sha256(os.path.join(d, n)),
                                               n))
                made.append(d)
            rc, text = run_py(COPIER, ["--config", m6["cfg_b"], "--out",
                                       p["out"], "--plan", "evil",
                                       "--execute"], m6_map())
            kept = os.path.exists(decoy)
            no_record = not os.path.exists(os.path.join(
                nas6, ".cratedigger", "records", "evil"))
            # the ledger, too, may not lead verify outside the NAS
            lpath = os.path.join(nas6, ".cratedigger", "ledger.csv")
            last, _ = ledger_of(nas6)
            row = dict(next(iter(last.values())), path="../decoy.cdpart")
            with open(lpath, "a", encoding="utf-8", newline="") as fh:
                csv.DictWriter(fh, fieldnames=list(row),
                               lineterminator="\r\n").writerow(row)
            rc2, text2 = verify_run6("nas")
            refused = []
            for bad in ("../x", "/abs", "a//b", "./a", "C:/x", "a/../b", ""):
                try:
                    G.check_rel(bad)
                except G.Refused:
                    refused.append(bad)
            nt_bad = []
            for bad in ("a\\..\\b", "\\\\srv\\x", "a/.. /b"):
                try:
                    G.check_rel(bad, nt=True)
                except G.Refused:
                    nt_bad.append(bad)
            fine = G.check_rel("Names/AC:DC/What?.flac")
            return (rc != 0 and "could leave" in text and kept and no_record
                    and rc2 == 1 and "unsafe path" in text2
                    and os.path.exists(decoy) and len(refused) == 7
                    and len(nt_bad) == 3 and len(fine) == 3,
                    "copy rc %s, decoy kept %s; verify rc %s; refused %d/7, "
                    "nt %d/3" % (rc, kept, rc2, len(refused), len(nt_bad)))
        record("M6", "a hand-edited plan or ledger can't reach outside the "
               "NAS", m6_crafted_paths)

        # ========================== SF: fixes from the first real-data run
        # A drive of its own, invented names. Only its Library folder is
        # listed; the music app, loose copies and documents live in it.
        sfdir = os.path.join(tmp, "sf")
        sfs = os.path.join(sfdir, "drive")
        lib = os.path.join(sfs, "Library")
        sfnas = os.path.join(sfdir, "nas")
        sfrec = os.path.join(sfdir, "recs")
        sfproj = os.path.join(sfdir, "project")
        sfout = os.path.join(sfproj, "output")
        sf = {}
        sf_vid = "vol-test-S"
        sf_map = {sfs: sf_vid, sfnas: "vol-test-SN", sfrec: "vol-test-SR",
                  sfproj: "vol-test-SW"}

        def sf_tree():
            if "cfg" in sf:
                return sf
            def song(rel, seed, rate=44100, **tags):
                messy.noise(os.path.join(lib, *rel.split("/")), seed,
                            rate=rate, tags=tags)
            song("The Testers/Show 1_2_3/01 Opener.flac", 901,
                 artist="The Testers", album="Show 1/2/3", title="Opener",
                 track="1")
            song("The Testers/Show 4_5_6/01 Closer.flac", 902,
                 artist="The Testers", album="Show 4/5/6", title="Closer",
                 track="1")
            for src, dst in (("The Testers/Show 1_2_3/01 Opener.flac",
                              "loose-a.flac"),
                             ("The Testers/Show 4_5_6/01 Closer.flac",
                              "loose-b.flac")):
                shutil.copyfile(os.path.join(lib, *src.split("/")),
                                os.path.join(lib, dst))
            song("Bjorn Testsson/Quiet Album/01 Hush.flac", 903,
                 artist="Bjorn Testsson", album="Quiet Album", title="Hush",
                 track="1")
            song("Bj\u00f6rn Testsson/Loud Album/01 Roar.flac", 904,
                 artist="Bj\u00f6rn Testsson", album="Loud Album",
                 title="Roar", track="1")
            song("Odds/Untagged/01 Thing.flac", 907, title="Thing")
            # left out; it sorts first, so it would be the keeper
            song("Memos/memo.flac", 908, title="Memo")
            os.makedirs(os.path.join(lib, "Tapes"))
            shutil.copyfile(os.path.join(lib, "Memos", "memo.flac"),
                            os.path.join(lib, "Tapes", "memo.flac"))
            song("Hi Res Testers/High Album/01 Air.flac", 905, rate=192000,
                 artist="Hi Res Testers", album="High Album", title="Air",
                 track="1")
            messy.noise(os.path.join(sfs, "Outside", "Outside.flac"), 906,
                        tags={"artist": "Nobody", "album": "Not Listed"})
            extras = {
                "Music/Music Library.musiclibrary/Library.musicdb": b"db",
                "Music/Music Library.musiclibrary/sentinel": b"",
                "Music/Media.localized/.localized/en.strings": b"x",
                "Music/iTunes Library.itl": b"itl",
                "Music/Media.localized/.Media Preferences.plist": b"p",
                "Documents/private notes.docx": b"private",
                "The Testers/Show 1_2_3/scans/back.jpg": b"jpg",
                "The Testers/Show 1_2_3/extras/deep/deep.jpg": b"jpg2",
                "The Testers/Show 1_2_3/Scans (600 dpi)/Hi-res/inlay.jpg":
                    b"jpg3",
                "The Testers/Show 1_2_3/extras/deep/deep.m3u": b"#EXTM3U",
                "The Testers/Show 1_2_3/extras/thing.dat": b"dat",
                "Pictures/holiday.jpg": b"photo",
            }
            for rel, data in extras.items():
                full = os.path.join(lib, *rel.split("/"))
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "wb") as fh:
                    fh.write(data)
            for d in (sfnas, sfrec, sfout):
                os.makedirs(d, exist_ok=True)
            vd = os.path.join(sfout, "volumes", sf_vid)
            os.makedirs(vd, exist_ok=True)
            steps = [
                (CENSUS, ["--root", lib, "--volume", sf_vid, "--out",
                          os.path.join(vd, "census.jsonl")]),
                (SCAN, ["--root", lib, "--volume", sf_vid, "--out",
                        os.path.join(vd, "raw_probe.jsonl"), "--from-census",
                        os.path.join(vd, "census.jsonl")]),
                (HASHES, ["--root", lib, "--volume", sf_vid, "--census",
                          os.path.join(vd, "census.jsonl"), "--out",
                          os.path.join(vd, "hashes.jsonl"), "--probe",
                          os.path.join(vd, "raw_probe.jsonl"), "--all"]),
                (QUALITY, ["--root", lib, "--volume", sf_vid, "--probe",
                           os.path.join(vd, "raw_probe.jsonl"), "--hashes",
                           os.path.join(vd, "hashes.jsonl"), "--out",
                           os.path.join(vd, "quality.jsonl")]),
                (BUILD, ["--raw", os.path.join(vd, "raw_probe.jsonl"),
                         "--out", sfout, "--leave-out",
                         json.dumps({sf_vid: ["Library/Memos"]})]),
            ]
            sf["steps"] = [run_py(sc, ar, sf_map) for sc, ar in steps]
            cfg = {"mode": "library", "output": "output", "records": [sfrec],
                   "volumes": [
                       {"id": sf_vid, "alias": "stick", "role": "source",
                        "leave_out": ["Library/Memos"]},
                       {"id": "vol-test-SN", "alias": "nas",
                        "role": "primary", "last_mount": sfnas}]}
            sf["cfg"] = os.path.join(sfproj, "cratedigger.json")
            with open(sf["cfg"], "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=1)
            sf["census"] = jsonl(os.path.join(vd, "census.jsonl"))
            sf["quality"] = jsonl(os.path.join(vd, "quality.jsonl"))
            return sf

        def sf_plan(run_id):
            # a run folder is written once, so each plan runs once
            if run_id not in sf.setdefault("plans", {}):
                t = sf_tree()
                rc, text = run_py(PLAN, ["--config", t["cfg"], "--out",
                                         sfout, "--run-id", run_id], sf_map)
                sf["plans"][run_id] = (rc, text, sheets(
                    os.path.join(sfout, "plan", run_id)))
            return sf["plans"][run_id]

        def sf_row(sh, rel):
            return next((f for f in sh.get("files", [])
                         if f["path"] == "Library/" + rel), {})

        def sf_census_kinds():
            t = sf_tree()
            kinds = {r["path"]: r["kind"] for r in t["census"]}
            k = lambda rel: kinds.get("Library/" + rel)   # noqa: E731
            want = {
                "Music/Music Library.musiclibrary/Library.musicdb":
                    "app_data",
                "Music/Music Library.musiclibrary/sentinel": "app_data",
                "Music/iTunes Library.itl": "app_data",
                "Music/Media.localized/.Media Preferences.plist":
                    "app_data",
                "Music/Media.localized/.localized/en.strings": "os_junk"}
            got = {r: k(r) for r in want}
            outside = [p for p in kinds if not p.startswith("Library/")]
            return (all(rc == 0 for rc, _ in t["steps"]) and got == want
                    and not outside,
                    "steps %s; kinds %s; outside the folder %s" % (
                        [rc for rc, _ in t["steps"]],
                        {r: v for r, v in got.items() if v != want[r]},
                        outside[:2]))
        record("SF", "census: the Music app's files are app data, not music",
               sf_census_kinds)

        def sf_slash():
            rc, text, sh = sf_plan("sf1")
            row = sf_row(sh, "The Testers/Show 1_2_3/01 Opener.flac")
            two = sf_row(sh, "The Testers/Show 4_5_6/01 Closer.flac")
            loose = [sf_row(sh, "loose-a.flac"), sf_row(sh, "loose-b.flac")]
            copied = {}
            for f in [row, two] + loose:
                if f.get("status") == "copy":
                    copied[f["sha256"]] = copied.get(f["sha256"], 0) + 1
            return (rc == 0 and row.get("dest_path") ==
                    "The Testers/Show 1_2_3/01 Opener.flac"
                    and two.get("dest_path") ==
                    "The Testers/Show 4_5_6/01 Closer.flac"
                    and sorted(copied.values()) == [1, 1]
                    and all(f.get("status") == "duplicate" for f in loose),
                    "rc %s; dest %s, %s; loose %s; copies per recording %s"
                    % (rc, row.get("dest_path"), two.get("dest_path"),
                       [f.get("status") for f in loose], copied))
        record("SF", "a / in a tag stays in one folder; loose copies of two "
               "albums are copied once", sf_slash)

        def sf_split_quality():
            # a bonus track the keeper lacks: MP3 in the second-ranked copy,
            # FLAC in the third. Same audio is copied once; different audio,
            # both, so the FLAC is never dropped for the MP3
            sys.path.insert(0, PKG)
            import identity as Id
            rec_of = {"k1": "R1", "m1": "R2", "f1": "R2", "c1": "R2"}
            group_of = {"k1": "R1#0", "m1": "R2#0", "f1": "R2#1",
                        "c1": "R2#0"}
            rungs = {"R1#0": 1, "R2#0": 1, "R2#1": 1}
            maps = (rec_of, group_of, rungs, set())
            d, u = Id.split_cluster(["k1"], [["m1"], ["f1"]], maps)
            d2, u2 = Id.split_cluster(["k1"], [["m1"], ["c1"]], maps)
            return (u == ["f1", "m1"] and d == []
                    and u2 == ["m1"] and [x["track"] for x in d2] == ["c1"]
                    and d2[0]["of"] == "m1" and d2[0]["rung"] == 1,
                    "lossy then lossless: dups %s unique %s; same audio: "
                    "dups %s unique %s" % (d, u, d2, u2))
        record("SF", "a track the keeper lacks keeps its better copy",
               sf_split_quality)

        def sf_spelling():
            rc, text, sh = sf_plan("sf1")
            a = sf_row(sh, "Bjorn Testsson/Quiet Album/01 Hush.flac")
            b = sf_row(sh, "Bj\u00f6rn Testsson/Loud Album/01 Roar.flac")
            one = (a.get("dest_path", "").split("/")[0] ==
                   b.get("dest_path", "").split("/")[0] ==
                   "Bj\u00f6rn Testsson")
            # a later plan meets the spelling already on the destination
            have = os.path.join(sfnas, "Bjorn Testsson")
            os.makedirs(have)
            try:
                rc2, _t, sh2 = sf_plan("sf2")
            finally:
                os.rmdir(have)
            b2 = sf_row(sh2, "Bj\u00f6rn Testsson/Loud Album/01 Roar.flac")
            copy_b2 = next((c for c in sh2.get("copies", [])
                            if c["source_path"] == b2.get("path")), {})
            return (rc == 0 and one and rc2 == 0
                    and b2.get("dest_path", "").startswith("Bjorn Testsson/")
                    and "on the destination" in copy_b2.get(
                        "rename_reason", ""),
                    "rc %s %s; plan 1: %s | %s; plan 2: %s (%s)" % (
                        rc, rc2, a.get("dest_path"), b.get("dest_path"),
                        b2.get("dest_path"), copy_b2.get("rename_reason")))
        record("SF", "one folder per artist, whatever the accents",
               sf_spelling)

        def sf_unsorted_below_folder():
            rc, text, sh = sf_plan("sf1")
            row = sf_row(sh, "Odds/Untagged/01 Thing.flac")
            return (rc == 0 and row.get("dest_path") ==
                    "_Unsorted/stick/Odds/Untagged/01 Thing.flac",
                    "rc %s; %s" % (rc, row.get("dest_path")))
        record("SF", "_Unsorted keeps the path below the folder the census "
               "listed", sf_unsorted_below_folder)

        def sf_leave_out():
            rc, text, sh = sf_plan("sf1")
            memo, tape = sf_row(sh, "Memos/memo.flac"), \
                sf_row(sh, "Tapes/memo.flac")
            with open(os.path.join(sfout, "library.json"),
                      encoding="utf-8") as fh:
                man = json.load(fh)
            in_cat = [t["path"] for r in man["releases"] for t in r["tracks"]
                      if t["path"].startswith("Library/Memos/")]
            with open(os.path.join(sfout, "plan", "sf1", "plan.json"),
                      encoding="utf-8") as fh:
                pj = json.load(fh)
            sys.path.insert(0, PKG)
            import volumes as Vo
            nfc = Vo.left_out("Re\u0301cits/x.flac", ["R\u00e9cits"])
            return (rc == 0 and memo.get("status") == "skipped"
                    and "left out" in memo.get("reason", "")
                    and tape.get("status") == "copy" and not in_cat
                    and man.get("left_out") == {sf_vid: ["Library/Memos"]}
                    and pj.get("left_out") == {sf_vid: ["Library/Memos"]}
                    and nfc,
                    "rc %s; memo %s (%s); its copy elsewhere %s; in the "
                    "catalogue %s; recorded %s / %s; NFC %s" % (
                        rc, memo.get("status"), memo.get("reason"),
                        tape.get("status"), in_cat, man.get("left_out"),
                        pj.get("left_out"), nfc))
        record("SF", "a left-out folder is skipped, and its copy elsewhere "
               "is still copied", sf_leave_out)

        def sf_leave_out_refusals():
            t = sf_tree()
            with open(t["cfg"], encoding="utf-8") as fh:
                base = json.load(fh)
            got = {}
            for name, paths in (("removed", None),
                                ("added", ["Library/Memos", "Library/Odds"]),
                                ("typo", ["Library/memos"])):
                c = json.loads(json.dumps(base))
                if paths is None:
                    c["volumes"][0].pop("leave_out")
                else:
                    c["volumes"][0]["leave_out"] = paths
                cp = os.path.join(sfproj, "cfg-%s.json" % name)
                with open(cp, "w", encoding="utf-8") as fh:
                    json.dump(c, fh)
                rc, text = run_py(PLAN, ["--config", cp, "--out", sfout,
                                         "--run-id", "sfx-" + name], sf_map)
                got[name] = (rc, text.strip().splitlines()[-1][:90]
                             if text.strip() else "")
            ok = (got["removed"][0] != 0 and "built leaving out" in
                  got["removed"][1] and got["added"][0] != 0
                  and "built leaving out" in got["added"][1]
                  and got["typo"][0] != 0
                  and "matches nothing" in got["typo"][1])
            return ok, "%s" % got
        record("SF", "the plan refuses a catalogue built with other "
               "leave_out paths, and a path that matches nothing",
               sf_leave_out_refusals)

        def sf_adoption():
            rc, text, sh = sf_plan("sf1")
            st = lambda rel: sf_row(sh, rel).get("status")  # noqa: E731
            why = lambda rel: sf_row(sh, rel).get("reason", "")  # noqa
            show = "The Testers/Show 1_2_3/"
            deep = sf_row(sh, show + "extras/deep/deep.jpg")
            art = sf_row(sh, show + "Scans (600 dpi)/Hi-res/inlay.jpg")
            sys.path.insert(0, PKG)
            import plan as Pl
            # loose tracks at the listed folder's root don't adopt a photo
            # below it; an album's art folders go at any depth, other
            # folders' pictures one down only
            top = {"path": "Users/me/Music"}
            alb = {"path": "Users/me/Music/A/Album"}
            unit = [Pl.adoptable("Users/me/Music/Photos/x.jpg", "image",
                                 top, set(), "Users/me/Music"),
                    Pl.adoptable("Photos/x.jpg", "image", {"path": ""},
                                 set(), ""),
                    Pl.adoptable("Users/me/Music/A/Album/Artwork/Hi/x.jpg",
                                 "image", alb, set(), "Users/me/Music"),
                    Pl.adoptable("Users/me/Music/A/Album/Photos/2019/x.jpg",
                                 "image", alb, set(), "Users/me/Music"),
                    Pl.adoptable("Users/me/Music/A/Album/Art/x/y.jpg",
                                 "image", alb, set(), "Users/me/Music"),
                    Pl.adoptable("Users/me/Music/A/Album/Artists I Met/x/"
                                 "y.jpg", "image", alb, set(),
                                 "Users/me/Music")]
            return (st("Documents/private notes.docx") == "skipped"
                    and "album's own" in why("Documents/private notes.docx")
                    and st("Music/Music Library.musiclibrary/Library.musicdb")
                    == "skipped"
                    and "app data" in why(
                        "Music/Music Library.musiclibrary/Library.musicdb")
                    and st(show + "scans/back.jpg") == "copy"
                    and st(show + "extras/deep/deep.jpg") == "skipped"
                    and art.get("status") == "copy"
                    and art.get("dest_path") == "The Testers/Show 1_2_3/"
                    "Scans (600 dpi)/Hi-res/inlay.jpg"
                    and st(show + "extras/deep/deep.m3u") == "skipped"
                    and st(show + "extras/thing.dat") == "skipped"
                    and st("Pictures/holiday.jpg") == "skipped"
                    and "album's own" in why("Pictures/holiday.jpg")
                    and unit == [False, False, True, False, True, False],
                    "docx %s; musicdb %s; scans %s; deep picture %s; art "
                    "folder %s (%s); "
                    "deep playlist %s; other one down %s; photo outside "
                    "the albums %s; adoptable %s" % (
                        st("Documents/private notes.docx"),
                        st("Music/Music Library.musiclibrary/Library.musicdb"),
                        st(show + "scans/back.jpg"), deep.get("status"),
                        art.get("status"), art.get("dest_path"),
                        st(show + "extras/deep/deep.m3u"),
                        st(show + "extras/thing.dat"),
                        st("Pictures/holiday.jpg"), unit))
        record("SF", "only an album's own files go with it, its art folders "
               "at any depth; documents, photos and app data stay",
               sf_adoption)

        def sf_quality_192k():
            t = sf_tree()
            row = next((r for r in t["quality"]
                        if r["path"].endswith("01 Air.flac")), {})
            return (bool(row) and not row.get("error"),
                    "row %s" % ({k: row.get(k) for k in ("error",)}
                                if row else "missing"))
        record("SF", "quality measures 192 kHz audio", sf_quality_192k)

        def sf_retire_scope():
            sys.path.insert(0, PKG)
            import retire as Rt
            t = sf_tree()
            vd = os.path.join(sfout, "volumes", sf_vid)
            scope = Rt.census_scope(vd)
            later = os.path.join(sfs, "added later.txt")
            with open(later, "w") as fh:
                fh.write("outside the folder")
            inside = os.path.join(lib, "added inside.txt")
            with open(inside, "w") as fh:
                fh.write("inside the folder")
            try:
                diffs = Rt.drive_differences(sfs, t["census"], scope)
            finally:
                os.remove(later)
                os.remove(inside)
            paths = [p for p, _ in diffs]
            return (scope == "Library"
                    and paths == ["Library/added inside.txt"],
                    "scope %r; differences %s" % (scope, paths))
        record("SF", "retire-check reads only the folder the census listed",
               sf_retire_scope)

        def sf_cli_folder():
            t = sf_tree()
            proj = os.path.join(sfdir, "cliproj")
            os.makedirs(proj, exist_ok=True)
            sf_map2 = dict(sf_map, **{proj: "vol-test-SC"})
            with open(os.path.join(proj, "cratedigger.json"), "w") as fh:
                json.dump({"mode": "library", "output": "output",
                           "volumes": [{"id": sf_vid, "alias": "stick",
                                        "role": "source",
                                        "last_mount": sfs}]}, fh)
            env = dict(os.environ, PYTHONIOENCODING="utf-8",
                       PYTHONPATH=os.path.abspath(os.path.join(PKG,
                                                               os.pardir)),
                       CRATEDIGGER_VOLUME_MAP=json.dumps(sf_map2))

            def cd(*a):
                p = subprocess.run([sys.executable, "-m", "cratedigger"]
                                   + list(a), cwd=proj, env=env,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT)
                return p.returncode, p.stdout.decode("utf-8", "replace")
            r1, t1 = cd("census", "--volume", "stick", "--folder", lib)
            r2, t2 = cd("scan", "--volume", "stick")
            l1 = cd("volumes", "leave-out", os.path.join(lib, "Memos"))
            l2 = cd("volumes", "leave-out", os.path.join(lib, "Memos"))
            l3 = cd("volumes", "leave-out", os.path.join(sfdir, "nowhere"))
            l4 = cd("volumes", "leave-out", sfs)
            with open(os.path.join(proj, "cratedigger.json")) as fh:
                lo = json.load(fh)["volumes"][0].get("leave_out")
            r3, t3 = cd("build")
            with open(os.path.join(proj, "output", "library.json"),
                      encoding="utf-8") as fh:
                built = json.load(fh)
            memo_cat = [t["path"] for r in built["releases"]
                        for t in r["tracks"] if "/Memos/" in t["path"]]
            leave = (l1[0] == 0 and l2[0] == 0 and "already" in l2[1]
                     and l3[0] != 0 and l4[0] != 0
                     and "can't be left out" in l4[1]
                     and lo == ["Library/Memos"] and r3 == 0
                     and built.get("left_out") == {sf_vid: ["Library/Memos"]}
                     and not memo_cat)
            leave_why = ("leave-out rc %s %s %s %s, saved %s, build rc %s, "
                         "catalogue %s / %s" % (
                             l1[0], l2[0], l3[0], l4[0], lo, r3,
                             built.get("left_out"), memo_cat))
            vd = os.path.join(proj, "output", "volumes", sf_vid)
            listed = jsonl(os.path.join(vd, "census.jsonl"))
            probed = jsonl(os.path.join(vd, "raw_probe.jsonl"))
            out_c = [r["path"] for r in listed
                     if not r["path"].startswith("Library/")]
            out_p = [r["path"] for r in probed
                     if not r["path"].startswith("Library/")]
            return (r1 == 0 and r2 == 0 and listed and probed
                    and not out_c and not out_p and leave,
                    "census rc %s, scan rc %s; outside the folder: census "
                    "%s, scan %s; %s; %s" % (r1, r2, out_c[:2], out_p[:2],
                                             leave_why,
                                             (t1 + t2).strip()[-120:]))
        record("SF", "census --folder, and scan keeps to that folder; "
               "volumes leave-out, and build leaves it out", sf_cli_folder)

        def sf_spelled_on():
            # macOS firmlinks, from canned / paths; on Windows abspath turns
            # them into drive paths, and the branch never runs there
            if os.sep != "/":
                raise Skip("macOS firmlinks: the canned paths need / "
                           "separators")
            sys.path.insert(0, PKG)
            import volumes as Vo
            disk = {"/", "/Users", "/Users/me", "/Users/me/Music",
                    "/System/Volumes/Data/Users/me/Music",
                    "/System/Volumes/Data/Users/me"}
            ex = disk.__contains__
            same = lambda a, b: True          # noqa: E731
            differ = lambda a, b: False       # noqa: E731
            m = "/System/Volumes/Data"
            # /Volumes is a firmlink too: a drive mounted there is reached
            # by both spellings, but is a device of its own
            disk |= {"/Volumes", "/Volumes/Stick", "/Volumes/Stick/out",
                     m + "/Volumes/Stick/out"}
            dev = lambda p: 2 if p.startswith("/Volumes/") else 1  # noqa
            got = [
                Vo.spelled_on("/Users/me/Music", m, True, ex, same, dev),
                Vo.spelled_on("/Users/me/out/new", m, True, ex, same, dev),
                Vo.spelled_on("/Users/me/Music", m, True, ex, differ, dev),
                Vo.spelled_on("/Users/me/Music", m, False, ex, same, dev),
                Vo.spelled_on(m + "/Users/me/Music", m, True, ex, same, dev),
                Vo.spelled_on("/Volumes/Stick/out", m, True, ex, same, dev)]
            want = [m + "/Users/me/Music", m + "/Users/me/out/new", None,
                    None, m + "/Users/me/Music", None]
            live = "not macOS"
            if sys.platform == "darwin" and os.path.isdir(m):
                # a real temporary folder, through its firmlink: the output
                # beside it is on the drive being read, and is refused
                here = os.path.realpath(sfdir)
                on = Vo.spelled_on(here, m)
                saved = os.environ.pop("CRATEDIGGER_VOLUME_MAP", None)
                try:
                    Vo.open_volume(on or here, None,
                                   os.path.join(here, "out"))
                    live = "output beside the source was allowed"
                except SystemExit as e:
                    live = ("refused" if "volume being read" in str(e)
                            else "exit: %s" % e)
                finally:
                    if saved is not None:
                        os.environ["CRATEDIGGER_VOLUME_MAP"] = saved
                if not (on and os.path.samefile(on, here)):
                    live = "not resolved: %r" % on
            return (got == want and live in ("refused", "not macOS"),
                    "%s; live: %s" % ("ok" if got == want else got, live))
        record("SF", "macOS: a home folder is on its Data volume, and output "
               "beside it is refused", sf_spelled_on)
    finally:
        for d in ("fixture", "again", "ro", "remount", "driveC"):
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
