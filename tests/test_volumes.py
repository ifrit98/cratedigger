"""Volume identity: one drive, one ID, whatever it is plugged into.

The parsers are tested on canned output from each operating system, so all
three paths run on every CI platform. One live check identifies the temp
folder's own volume, so the Windows ctypes path and the macOS df/diskutil
path really run on the machines that have them.

The CLI checks run `python -m cratedigger` from a folder outside the repo,
the way it runs once installed, with the test volume map set so nothing
real is touched.
"""
import csv
import json
import ntpath
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.join(HERE, os.pardir)
sys.path.insert(0, os.path.join(REPO, "cratedigger"))

import volumes as V  # noqa: E402

CASE_COUNT = 0          # set in main()


def main():
    global CASE_COUNT
    fails = []
    count = [0]

    def check(name, ok, detail=""):
        count[0] += 1
        if not ok:
            fails.append((name, detail))
        print("%s  %-52s %s" % ("PASS" if ok else "FAIL", name, detail))

    def skip(name, why):
        count[0] += 1
        print("SKIP  %-52s %s" % (name, why))

    saved_map = os.environ.pop(V.MAP_ENV, None)
    tmp = tempfile.mkdtemp(prefix="cratedigger_vol_")
    try:
        # ---- filesystem names fold to one spelling ------------------------
        pairs = {"NTFS": "ntfs", "ntfs3": "ntfs", "FAT32": "fat",
                 "vfat": "fat", "msdos": "fat", "exFAT": "exfat",
                 "hfsplus": "hfs", "apfs": "apfs", "ext4": "ext",
                 "CDFS": "iso9660", "": "unknown"}
        got = {k: V.canon_fs(k) for k in pairs}
        check("filesystem names fold to one spelling", got == pairs,
              str({k: v for k, v in got.items() if pairs[k] != v}))

        # ---- one NTFS / FAT / exFAT drive, one ID on Windows and Linux ----
        # Canned mounts are folders under tmp: finish() looks for a marker
        # at the mount, and on the workbench E:, F: and G: are old drives.
        fake = {k: os.path.join(tmp, k) for k in ("E", "F", "G", "old",
                                                  "card", "m")}
        win_ntfs = V.finish(V.from_windows(
            fake["E"], "OLDLAPTOP", 0x5E6F7A8B, "NTFS", 3, 10 ** 12))
        lin_ntfs = V.finish(V.from_linux(V.parse_findmnt(json.dumps(
            {"filesystems": [{"target": fake["old"], "source": "/dev/sdb1",
                              "fstype": "ntfs3",
                              "uuid": "1A2B3C4D5E6F7A8B",
                              "label": "OLDLAPTOP"}]}))))
        check("NTFS: Windows serial = low half of Linux UUID",
              win_ntfs["volume_id"] == lin_ntfs["volume_id"]
              == "vol-ntfs-5E6F7A8B",
              "%s / %s" % (win_ntfs["volume_id"], lin_ntfs["volume_id"]))

        win_fat = V.finish(V.from_windows(
            fake["F"], "CARD", 0x1A2B3C4D, "FAT32", 2, None))
        lin_fat = V.finish(V.from_linux({
            "mount": fake["card"], "source": "/dev/sdc1", "fstype": "vfat",
            "uuid": "1A2B-3C4D", "label": "CARD"}))
        win_ex = V.finish(V.from_windows(
            fake["G"], "X", 0x0000ABCD, "exFAT", 2, None))
        lin_ex = V.finish(V.from_linux({
            "mount": fake["m"], "source": "/dev/sdd1", "fstype": "exfat",
            "uuid": "0000-ABCD", "label": "X"}))
        check("FAT and exFAT: same ID on Windows and Linux",
              win_fat["volume_id"] == lin_fat["volume_id"]
              == "vol-fat-1A2B3C4D"
              and win_ex["volume_id"] == lin_ex["volume_id"]
              == "vol-exfat-0000ABCD",
              "%s %s %s %s" % (win_fat["volume_id"], lin_fat["volume_id"],
                               win_ex["volume_id"], lin_ex["volume_id"]))

        # ---- macOS --------------------------------------------------------
        source, mount = V.parse_df(
            "Filesystem   512-blocks      Used Available Capacity  "
            "Mounted on\n/dev/disk4s1  1953458112 100 1953458012     1%    "
            "/Volumes/USB DISK 2\n")
        plist = plistlib.dumps({
            "VolumeUUID": "3B3DC941-E27D-476D-BF38-FE42F5BD7405",
            "VolumeName": "Old Mac", "FilesystemType": "hfs",
            "MountPoint": fake["old"], "TotalSize": 10 ** 12})
        mac = V.finish(V.from_diskutil(plist))
        check("macOS: df mount with spaces; diskutil UUID",
              mount == "/Volumes/USB DISK 2" and source == "/dev/disk4s1"
              and mac["volume_id"]
              == "vol-hfs-3B3DC941E27D476DBF38FE42F5BD7405",
              "%r %s" % (mount, mac["volume_id"]))
        check("macOS: smb and nfs mounts are network shares",
              V.is_remote_source("//media_ingest@NAS/Music")
              and V.is_remote_source("nas:/volume1/Music")
              and not V.is_remote_source("/dev/disk4s1"))

        # ---- network shares: the marker, and only the marker --------------
        share = os.path.join(tmp, "share")
        os.makedirs(share)
        unmarked = V.finish(V.from_windows(
            share, "", 0x12345678, "NTFS", V.DRIVE_REMOTE, None))
        check("a share's server-made serial is not used",
              unmarked["volume_id"] is None and unmarked["error"],
              str(unmarked["error"])[:50])
        mdir = os.path.join(share, V.MARKER_DIR)
        os.makedirs(mdir)
        with open(os.path.join(mdir, V.MARKER_FILE), "w") as fh:
            json.dump({"volume_id": "vol-mark-5f2c9e"}, fh)
        marked = V.finish(V.from_windows(
            share, "", 0x12345678, "NTFS", V.DRIVE_REMOTE, None))
        cifs = V.finish(V.from_linux({
            "mount": share, "source": "//nas/Music", "fstype": "cifs",
            "uuid": None, "label": None}))
        check("a share is identified by its marker",
              marked["volume_id"] == cifs["volume_id"] == "vol-mark-5f2c9e"
              and marked["source"] == "marker",
              "%s %s" % (marked["volume_id"], cifs["volume_id"]))
        # a local drive carrying a copy of the NAS's marker (the USB backup)
        local = V.finish(V.from_windows(
            share, "BACKUP", 0xCAFEF00D, "NTFS", 3, None))
        check("a drive with a serial keeps it, and shows the marker",
              local["volume_id"] == "vol-ntfs-CAFEF00D"
              and local["marker"] == "vol-mark-5f2c9e",
              "%s marker=%s" % (local["volume_id"], local["marker"]))
        with open(os.path.join(mdir, V.MARKER_FILE), "w") as fh:
            fh.write('{"volume_id": "E:\\\\"}')
        bad = V.finish(V.from_linux({
            "mount": share, "source": "//nas/Music", "fstype": "cifs",
            "uuid": None, "label": None}))
        check("an invalid marker identifies nothing",
              bad["volume_id"] is None and "marker" in (bad["error"] or ""),
              str(bad["error"])[-40:])
        nouuid = V.finish(V.from_linux({
            "mount": tmp, "source": "tmpfs", "fstype": "tmpfs",
            "uuid": None, "label": None}))
        check("no serial and no marker: unknown, not a guess",
              nouuid["volume_id"] is None and nouuid["error"],
              str(nouuid["error"])[:50])

        # ---- the test map -------------------------------------------------
        outer = os.path.join(tmp, "outer")
        inner = os.path.join(outer, "inner")
        os.makedirs(inner)
        os.environ[V.MAP_ENV] = json.dumps({outer: "vol-test-O",
                                            inner: "vol-test-I"})
        try:
            a = V.identify(os.path.join(inner, "x"))
            b = V.identify(outer)
            c = V.identify(tmp)
            check("map: the deepest folder wins",
                  a["volume_id"] == "vol-test-I"
                  and b["volume_id"] == "vol-test-O"
                  and V.relative_to(os.path.join(inner, "x"), a["mount"])
                  == "x", "%s %s" % (a["volume_id"], b["volume_id"]))
            check("map: nothing outside it is identified",
                  c["volume_id"] is None and V.MAP_ENV in c["error"])
            moved = os.path.join(tmp, "moved")
            os.makedirs(moved)
            os.environ[V.MAP_ENV] = json.dumps({moved: "vol-test-O"})
            check("where() finds a volume at its new mount",
                  V.where("vol-test-O", [outer]) == os.path.abspath(moved)
                  and V.where("vol-test-gone") is None)
        finally:
            os.environ.pop(V.MAP_ENV, None)

        # ---- long Windows paths ------------------------------------------
        lp = V.long_path("E:\\Music\\A", nt=True)
        unc = V.long_path("\\\\NAS\\Music\\A", nt=True)
        deep = "E:\\" + "\\".join(["x" * 50] * 6) + "\\t.flac"
        check("long paths: extended form, and back when short",
              lp == "\\\\?\\E:\\Music\\A"
              and unc == "\\\\?\\UNC\\NAS\\Music\\A"
              and V.long_path(lp, nt=True) == lp
              and V.short_path(lp, nt=True) == "E:\\Music\\A"
              and V.short_path(V.long_path(deep, nt=True), nt=True)
              .startswith("\\\\?\\")
              and V.long_path("/x", nt=False) == "/x", "%s %s" % (lp, unc))
        check("long paths: relative paths survive the prefix",
              ntpath.relpath(V.long_path(deep, nt=True),
                             V.long_path("E:\\", nt=True))
              == deep[3:], "")

        # ---- the real thing, on this machine ------------------------------
        live = V.identify(tempfile.gettempdir())
        if live["volume_id"]:
            check("live: the temp folder's volume is identified",
                  live["volume_id"].startswith("vol-")
                  and live["source"] == "serial",
                  "%s at %s" % (live["volume_id"], live["mount"]))
        elif sys.platform.startswith("linux") and live.get("fs_type") in (
                "tmpfs", "overlay", "unknown", None):
            skip("live: the temp folder's volume is identified",
                 "temp folder on %s, which has no serial: %s"
                 % (live.get("fs_type"), live.get("error")))
        else:
            check("live: the temp folder's volume is identified", False,
                  str(live.get("error")))

        if os.name == "nt":
            # The ctypes path against Windows' own answer for the same disk.
            drive = os.path.splitdrive(tempfile.gettempdir())[0]
            p = subprocess.run(["cmd", "/c", "vol", drive],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
            out = p.stdout.decode("ascii", "replace")
            m = re.search(r"\b([0-9A-F]{4})-([0-9A-F]{4})\b", out)
            want = m.group(1) + m.group(2) if m else None
            got = re.sub(r"[^0-9A-F]", "", (live.get("serial") or "").upper())
            check("live: the serial matches Windows' own vol",
                  want is not None and got == want,
                  "cratedigger %s, vol %s: %s" % (got, want,
                                                   out.strip()[-60:]))

            # A path on another drive: os.path.relpath raises there, and
            # relative_to must say "outside", not crash. The letter is one no
            # drive has and Windows doesn't remember as a network mapping, so
            # nothing is reached or reconnected.
            import ctypes
            import string
            import winreg
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Network") as k:
                    remembered = {winreg.EnumKey(k, i).upper() for i in
                                  range(winreg.QueryInfoKey(k)[0])}
            except OSError:
                remembered = set()
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            free = next((c for i, c in enumerate(string.ascii_uppercase)
                         if i >= 3 and not mask & (1 << i)
                         and c not in remembered), None)
            if free is None:
                skip("relative_to: another drive is outside, not a crash",
                     "no unused drive letter")
            else:
                other = free + ":\\records"
                here = tempfile.gettempdir()
                try:
                    res = (V.relative_to(other, here), V.inside(other, here),
                           V.relative_to(os.path.join(here, "a"), here))
                except Exception as e:  # noqa: BLE001 - a crash fails
                    res = "%s: %s" % (type(e).__name__, e)
                check("relative_to: another drive is outside, not a crash",
                      res == (None, False, "a"), "%s vs %s: %s" % (
                          other, here, res))

        # ---- the CLI, as installed ----------------------------------------
        drive = os.path.join(tmp, "drive")
        os.makedirs(drive)
        proj = os.path.join(tmp, "project")
        os.makedirs(proj)
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYTHONPATH=os.path.abspath(REPO))
        env[V.MAP_ENV] = json.dumps({drive: "vol-test-D"})

        def cd(*args):
            p = subprocess.run([sys.executable, "-m", "cratedigger"]
                               + list(args), cwd=proj, env=env,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
            return p.returncode, p.stdout.decode("utf-8", "replace")

        rc, text = cd("volumes", "add", drive, "--alias", "old-laptop")
        with open(os.path.join(proj, "cratedigger.json")) as fh:
            cfg = json.load(fh)
        vols = cfg.get("volumes", [])
        check("cli: volumes add writes the config only",
              rc == 0 and len(vols) == 1 and vols[0]["id"] == "vol-test-D"
              and vols[0]["role"] == "source"
              and os.listdir(drive) == [], text.strip()[-60:])
        rc1, t1 = cd("volumes", "add", drive, "--alias", "old-laptop")
        rc2, t2 = cd("volumes", "add", drive, "--alias", "again")
        rc3, t3 = cd("volumes", "add", tmp, "--alias", "outside")
        rc4, t4 = cd("volumes", "add", drive, "--alias", "bk",
                     "--role", "backup")
        check("cli: duplicates, unknown volumes, bare backups refused",
              rc1 and "alias 'old-laptop' is already" in t1
              and rc2 and "vol-test-D is already registered" in t2
              and rc3 and "cannot register" in t3
              and rc4 and "--replica-of" in t4,
              "exit %s %s %s %s" % (rc1, rc2, rc3, rc4))
        rc, text = cd("volumes", "list")
        rcw, where = cd("volumes", "where", "old-laptop")
        check("cli: volumes list and where",
              rc == 0 and "old-laptop" in text and "vol-test-D" in text
              and rcw == 0
              and os.path.normcase(where.strip())
              == os.path.normcase(os.path.abspath(drive)),
              where.strip()[-60:])

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            skip("cli: census, scan, build on a registered drive",
                 "ffmpeg/ffprobe not found")
            skip("cli: hash needs a census, then checksums the drive",
                 "ffmpeg/ffprobe not found")
            skip("cli: quality, build with identity, duplicates on drives",
                 "ffmpeg/ffprobe not found")
            skip("cli: fingerprint a drive, or say fpcalc is missing",
                 "ffmpeg/ffprobe not found")
            skip("cli: plan, check, and clean leaves the restore record",
                 "ffmpeg/ffprobe not found")
            skip("cli: copy, verify, retire-check; clean makes a plan stale",
                 "ffmpeg/ffprobe not found")
            skip("cli: a backup is registered by its own serial, not the "
                 "NAS's marker", "ffmpeg/ffprobe not found")
        else:
            album = os.path.join(drive, "Artist", "Album")
            os.makedirs(album)
            subprocess.run(["ffmpeg", "-loglevel", "quiet", "-y", "-f",
                            "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t",
                            "1", os.path.join(album, "01 Track.wav")],
                           check=True)
            before = sorted(os.listdir(drive))
            r0, c0 = cd("hash", "--volume", "old-laptop")
            r1, c1 = cd("census", "--volume", "old-laptop")
            r2, c2 = cd("scan", "--volume", "old-laptop")
            r3, c3 = cd("build")
            r4, c4 = cd("views")
            r5, c5 = cd("hash", "--volume", "old-laptop")
            vdir = os.path.join(proj, "output", "volumes", "vol-test-D")
            hrows = []
            if os.path.exists(os.path.join(vdir, "hashes.jsonl")):
                with open(os.path.join(vdir, "hashes.jsonl"),
                          encoding="utf-8") as fh:
                    hrows = [json.loads(ln) for ln in fh if ln.strip()]
            man = {}
            if os.path.exists(os.path.join(proj, "output", "library.json")):
                with open(os.path.join(proj, "output", "library.json"),
                          encoding="utf-8") as fh:
                    man = json.load(fh)
            tracks = [t for r in man.get("releases", [])
                      for t in r["tracks"]]
            check("cli: census, scan, build on a registered drive",
                  r1 == r2 == r3 == 0
                  and os.path.exists(os.path.join(vdir, "census.jsonl"))
                  and [v["volume_id"] for v in man.get("volumes", [])]
                  == ["vol-test-D"]
                  and [t["path"] for t in tracks]
                  == ["Artist/Album/01 Track.wav"]
                  and man["files"]["vol-test-D"]["files"] == 1
                  and sorted(os.listdir(drive)) == before,
                  "exit %s %s %s; %s" % (r1, r2, r3, (c1 + c2 + c3)[-80:]))
            check("cli: views refuses a drives-only project",
                  r4 != 0 and "no library folder" in c4, c4.strip()[-60:])
            check("cli: hash needs a census, then checksums the drive",
                  r0 != 0 and "no census of old-laptop" in c0
                  and r5 == 0
                  and [(h["path"], h["damaged"], bool(h["audio_md5"]))
                       for h in hrows]
                  == [("Artist/Album/01 Track.wav", False, True)]
                  and sorted(os.listdir(drive)) == before,
                  "exit %s %s; %s" % (r0, r5, (c0 + c5).strip()[-80:]))

            # the commands the owner types at the first dry run, in order
            r6, c6 = cd("quality", "--volume", "old-laptop")
            r9, c9 = cd("fingerprint", "--volume", "old-laptop")
            r7, c7 = cd("build")
            r8, c8 = cd("duplicates")
            man = {}
            if os.path.exists(os.path.join(proj, "output", "library.json")):
                with open(os.path.join(proj, "output", "library.json"),
                          encoding="utf-8") as fh:
                    man = json.load(fh)
            src = (man.get("identity") or {}).get("sources", {}).get(
                "vol-test-D", {})
            check("cli: quality, build with identity, duplicates on drives",
                  r6 == r7 == r8 == 0
                  and os.path.exists(os.path.join(vdir, "quality.jsonl"))
                  and src.get("hashes") is True and src.get("quality") is True
                  and "no library folder" not in c8
                  and ("duplicates.html" in c8 or "nothing to resolve" in c8)
                  and sorted(os.listdir(drive)) == before,
                  "exit %s %s %s; %s" % (r6, r7, r8,
                                         (c6 + c7 + c8).strip()[-100:]))
            # optional: without fpcalc it says so and the chain goes on
            fp_ok = (src.get("fingerprints") is True
                     and "1 too short" in c9) if shutil.which("fpcalc") \
                else ("fpcalc not found" in c9
                      and src.get("fingerprints") is False)
            check("cli: fingerprint a drive, or say fpcalc is missing",
                  r9 == 0 and fp_ok and sorted(os.listdir(drive)) == before,
                  "exit %s; %s" % (r9, c9.strip()[-100:]))

            # the plan: a folder standing in for the NAS, a record folder on
            # its own drive; `clean all` must leave every record
            nas = os.path.join(tmp, "nas")
            recs = os.path.join(tmp, "records")
            os.makedirs(nas)
            os.makedirs(recs)
            env[V.MAP_ENV] = json.dumps({drive: "vol-test-D",
                                         nas: "vol-test-NAS",
                                         recs: "vol-test-REC"})
            ra, ta = cd("volumes", "add", nas, "--alias", "nas",
                        "--role", "primary")
            with open(os.path.join(proj, "cratedigger.json")) as fh:
                cfg = json.load(fh)
            cfg["records"] = [recs]
            with open(os.path.join(proj, "cratedigger.json"), "w") as fh:
                json.dump(cfg, fh, indent=1)
            rp, tp = cd("plan", "--run-id", "t1")
            rk, tk = cd("plan", "--check", "t1")
            nas0 = os.listdir(nas)
            # copy: a dry run, then for real; verify; retire-check
            rd, td = cd("copy", "--plan", "t1")
            nas1 = os.listdir(nas)
            rx, tx = cd("copy", "--plan", "t1", "--execute")
            rv, tv = cd("verify", "--volume", "nas")
            rr, tr = cd("retire-check", "--volume", "old-laptop")
            rl, tl = cd("clean", "all", "--yes")
            rs, ts = cd("copy", "--plan", "t1", "--execute")
            kept = [os.path.join(proj, "output", "plan", "t1", "files.csv"),
                    os.path.join(recs, "t1", "files.csv")]
            check("cli: plan, check, and clean leaves the restore record",
                  ra == rp == rk == rl == 0
                  and all(os.path.exists(k) for k in kept)
                  and "checks passed" in tk and nas0 == []
                  and sorted(os.listdir(drive)) == before,
                  "exit %s %s %s %s; %s" % (ra, rp, rk, rl,
                                            (ta + tp + tk).strip()[-160:]))
            ledger = os.path.join(nas, ".cratedigger", "ledger.csv")
            rows = []
            if os.path.exists(ledger):
                with open(ledger, encoding="utf-8-sig") as fh:
                    rows = list(csv.DictReader(fh))
            # a backup the NAS's marker identifies is refused; one with its
            # own serial that carries the marker is accepted, with a note
            usb = os.path.join(tmp, "usb")
            os.makedirs(usb)
            env[V.MAP_ENV] = json.dumps({drive: "vol-test-D",
                                         nas: "vol-test-NAS",
                                         recs: "vol-test-REC",
                                         usb: "vol-test-NAS"})
            rb1, tb1 = cd("volumes", "add", usb, "--alias", "nas-usb",
                          "--role", "backup", "--replica-of", "nas")
            env[V.MAP_ENV] = json.dumps({drive: "vol-test-D",
                                         nas: "vol-test-NAS",
                                         recs: "vol-test-REC",
                                         usb: {"volume_id": "vol-test-USB",
                                               "marker": "vol-test-NAS"}})
            rb2, tb2 = cd("volumes", "add", usb, "--alias", "nas-usb",
                          "--role", "backup", "--replica-of", "nas")
            check("cli: a backup is registered by its own serial, not the "
                  "NAS's marker",
                  rb1 != 0 and "own serial" in tb1 and rb2 == 0
                  and "carries a cratedigger marker" in tb2
                  and os.listdir(usb) == [],
                  "exit %s %s; %s" % (rb1, rb2, (tb1 + tb2).strip()[-160:]))
            check("cli: copy, verify, retire-check; clean makes a plan stale",
                  rd == 0 and nas1 == [] and "dry run" in td
                  and rx == 0 and len(rows) == 1 and rv == 0
                  and rr == 1 and "no backup of nas" in tr
                  and rs != 0 and "stale" in ts
                  and sorted(os.listdir(drive)) == before,
                  "exit %s %s %s %s %s; %s" % (
                      rd, rx, rv, rr, rs, (tx + tv + tr + ts).strip()[-200:]))
    finally:
        os.environ.pop(V.MAP_ENV, None)
        if saved_map is not None:
            os.environ[V.MAP_ENV] = saved_map
        shutil.rmtree(tmp, ignore_errors=True)

    CASE_COUNT = count[0]
    print("\n%d/%d passed" % (count[0] - len(fails), count[0]))
    for name, detail in fails:
        print("  %s: %s" % (name, detail))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
