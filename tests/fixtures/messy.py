"""Fake source drives with every problem a scattered music collection has.

    python tests/fixtures/messy.py OUTDIR      # build them to look at

    from fixtures import messy
    made = messy.build(tmpdir)
    made["drives"]["A"], made["drives"]["B"]   # two folders, one per "drive"
    made["cases"]["2"]["files"]                # [(drive, relpath), ...]
    made["skipped"]                            # {case: why} where impossible

Built for the consolidation work (M0 of the implementation plan). Every case
the plan names is here, made with ffmpeg in seconds, so each milestone can
be developed and proven before a real drive is plugged in:

     1  drive A: a tidy FLAC album (a seeded tune per track over white
        noise: fingerprints apart, content up to 22 kHz)
     2  drive B: the same album, files renamed, bytes identical
     3  drive B: the same album retagged (bytes differ, audio identical)
     4  drive B: a lossy copy (MP3 320k; AAC if ffmpeg has no LAME)
     5  drive B: a "FLAC" made from a 128k lossy file (fake lossless)
    6a  drive A: 16-bit audio in a 24-bit FLAC (padded bits)
    6b  drive A: 44.1 kHz audio resampled to 96 kHz (upsampled)
     7  drive A: WMA, raw AAC, MKA, TTA, WavPack, MP2 (formats the scan
        does not see yet)
     8  drive A: AAC and ALAC inside .m4a
     9  both drives: the same relative path holding different music;
        drive B's copy alone has a cover image
    10  drive B: the bonus-album copy has one track more than drive A's
    11  drive A: a truncated FLAC
    12  drive A: a .zip of an album, an .iso, a .mkv (listed, never opened),
        and a FLAC that has lost its extension
    13  drive A: Mac and Windows junk (._ files, .DS_Store, Thumbs.db, ...)
        and a $RECYCLE.BIN folder holding a deleted track
    14  drive B: names exFAT/NTFS reject, an NFD-normalised name, a
        case-only clash -- each made only where this filesystem allows it
    15  drive A: DSD64 and DSD512 .dsf files (written by dsf_writer.py)
    16  helpers: set_readonly()/clear_readonly() for the source tripwire
    17  helper: corrupt() flips one byte, for verify's damage test

Deterministic: noise is seeded, so a rebuild yields the same audio. Needs
ffmpeg on PATH; standard library otherwise.
"""
import os
import random
import shutil
import stat
import subprocess
import sys
import unicodedata
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
from dsf_writer import write_dsf, DSD64, DSD512  # noqa: E402

SECONDS = 2
TUNE_SECONDS = 8      # case 1's originals: long enough to fingerprint
ALBUM_ONE = "Album One"
ARTIST = "Fixture Artist"


# ----------------------------------------------------------------- helpers

def have_ffmpeg():
    return bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))


def encoders():
    """Names of the audio/video encoders this ffmpeg build has."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    names = set()
    for line in out.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in "AV":
            names.add(parts[1])
    return names


def ff(*args):
    """Run ffmpeg quietly; raise on failure so a broken fixture is loud."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
           "-y"] + list(args)
    subprocess.run(cmd, check=True)


def noise(out, seed, seconds=SECONDS, rate=44100, extra=(), tags=None):
    """Seeded stereo white noise, so the file has content to Nyquist."""
    os.makedirs(os.path.dirname(out), exist_ok=True)
    args = ["-f", "lavfi", "-i",
            "anoisesrc=d=%s:c=white:r=%d:a=0.3:seed=%d" % (seconds, rate, seed),
            "-ac", "2"]
    for k, v in (tags or {}).items():
        args += ["-metadata", "%s=%s" % (k, v)]
    ff(*(args + list(extra) + [out]))


def tune(out, seed, seconds=TUNE_SECONDS, rate=44100, extra=(), tags=None):
    """A seeded sequence of half-second notes over a white-noise floor.

    Noise alone fingerprints alike whatever its seed (Chromaprint looks at
    pitch classes), so tracks that stand for different recordings carry a
    tune; the noise keeps content to Nyquist for the quality checks.
    """
    os.makedirs(os.path.dirname(out), exist_ok=True)
    r = random.Random(seed)
    n = int(seconds / 0.5)
    args = []
    for _ in range(n):
        f = round(220 * 2 ** (r.randrange(24) / 12.0), 2)
        args += ["-f", "lavfi", "-i", "sine=f=%s:d=0.5:r=%d" % (f, rate)]
    graph = ("".join("[%d:a]" % i for i in range(n))
             + "concat=n=%d:v=0:a=1,volume=0.5[t];" % n
             + "anoisesrc=d=%s:c=white:r=%d:a=0.1:seed=%d[n];" % (
                 seconds, rate, seed)
             + "[t][n]amix=inputs=2:normalize=0,"
               "aformat=channel_layouts=stereo[o]")
    args += ["-filter_complex", graph, "-map", "[o]"]
    for k, v in (tags or {}).items():
        args += ["-metadata", "%s=%s" % (k, v)]
    ff(*(args + list(extra) + [out]))


def copy(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)


def set_readonly(tree):
    """Make every file and folder under `tree` read-only (case 16).

    On Windows only files take the read-only attribute; that is enough for
    the tripwire, because every write path opens a file.
    """
    for dirpath, dirs, files in os.walk(tree):
        for f in files:
            os.chmod(os.path.join(dirpath, f), stat.S_IREAD)
        if os.name != "nt":
            os.chmod(dirpath, stat.S_IREAD | stat.S_IEXEC)


def clear_readonly(tree):
    """Undo set_readonly so a temp directory can be removed."""
    for dirpath, dirs, files in os.walk(tree, topdown=True):
        if os.name != "nt":
            os.chmod(dirpath, stat.S_IRWXU)
        for d in dirs:
            if os.name != "nt":
                os.chmod(os.path.join(dirpath, d), stat.S_IRWXU)
        for f in files:
            os.chmod(os.path.join(dirpath, f), stat.S_IREAD | stat.S_IWRITE)


def corrupt(path, offset=None):
    """Flip one byte in the middle of a file (case 17). Size is unchanged."""
    size = os.path.getsize(path)
    pos = size // 2 if offset is None else offset
    with open(path, "r+b") as fh:
        fh.seek(pos)
        b = fh.read(1)
        fh.seek(pos)
        fh.write(bytes([b[0] ^ 0xFF]))
    return pos


# ------------------------------------------------------------------- build

def build(base):
    """Build drives A and B under `base`. Returns a description of them."""
    if not have_ffmpeg():
        raise RuntimeError("ffmpeg and ffprobe are needed to build fixtures")
    enc = encoders()
    A = os.path.join(base, "driveA")
    B = os.path.join(base, "driveB")
    os.makedirs(A, exist_ok=True)
    os.makedirs(B, exist_ok=True)
    drives = {"A": A, "B": B}
    cases, skipped = {}, {}

    def rel(drive, path):
        return (drive, os.path.relpath(path, drives[drive]).replace("\\", "/"))

    def add(case, drive, path, **info):
        c = cases.setdefault(case, {"files": [], "info": {}})
        c["files"].append(rel(drive, path))
        c["info"].update(info)

    # 1 -- the tidy original
    album_a = os.path.join(A, "Music", ARTIST, ALBUM_ONE)
    originals = []
    for i in (1, 2, 3):
        p = os.path.join(album_a, "0%d Track %d.flac" % (i, i))
        tune(p, seed=i, extra=["-sample_fmt", "s16"],
             tags={"TITLE": "Track %d" % i, "ARTIST": ARTIST,
                   "ALBUM": ALBUM_ONE, "DATE": "2001",
                   "TRACKNUMBER": str(i)})
        originals.append(p)
        add("1", "A", p)

    # 2 -- byte-identical copies under new names
    jazz = os.path.join(B, "Jazz", "%s - %s (2001)" % (ARTIST, ALBUM_ONE))
    for i, src in enumerate(originals, 1):
        p = os.path.join(jazz, "%s - Track %d.flac" % (ARTIST, i))
        copy(src, p)
        add("2", "B", p, copy_of=[rel("A", o) for o in originals])

    # 3 -- retagged: stream copied, so the audio is untouched
    retag = os.path.join(B, "Retagged", ALBUM_ONE)
    os.makedirs(retag, exist_ok=True)
    for i, src in enumerate(originals, 1):
        p = os.path.join(retag, "0%d Track %d.flac" % (i, i))
        ff("-i", src, "-map", "0", "-c", "copy", "-map_metadata", "0",
           "-metadata", "TITLE=Track %d (Remaster)" % i,
           "-metadata", "GENRE=Jazz", p)
        add("3", "B", p)

    # sidecars of cases 1 to 3: the same cover in each copy, and notes that
    # differ, so the plan has to decide what a copy not kept leaves behind
    side = []
    for drive_, folder in (("A", album_a), ("B", jazz), ("B", retag)):
        cover_ = os.path.join(folder, "folder.jpg")
        with open(cover_, "wb") as fh:
            fh.write(b"\xff\xd8\xff\xe0" + b"Album One cover" + b"\0" * 48)
        notes = os.path.join(folder, "info.nfo")
        with open(notes, "w", encoding="utf-8") as fh:
            fh.write("ripped to %s:%s\n" % (drive_, rel(drive_, folder)[1]))
        side.append((rel(drive_, cover_), rel(drive_, notes)))
    cases["1"]["info"]["sidecars"] = side

    # 4 -- a lossy copy of the same album; 5 -- a fake lossless from 128k
    if "libmp3lame" in enc:
        lossy_ext, lossy_codec = ".mp3", ["-c:a", "libmp3lame"]
    else:
        lossy_ext, lossy_codec = ".m4a", ["-c:a", "aac"]
    mp3dir = os.path.join(B, "MP3", ARTIST, ALBUM_ONE)
    fakedir = os.path.join(B, "FLAC", ARTIST, ALBUM_ONE + " [FLAC]")
    os.makedirs(mp3dir, exist_ok=True)
    os.makedirs(fakedir, exist_ok=True)
    scratch = os.path.join(base, "_scratch")
    os.makedirs(scratch, exist_ok=True)
    for i, src in enumerate(originals, 1):
        p = os.path.join(mp3dir, "0%d Track %d%s" % (i, i, lossy_ext))
        ff("-i", src, *lossy_codec, "-b:a", "320k", "-map_metadata", "0", p)
        add("4", "B", p, codec=lossy_codec[1])
        low = os.path.join(scratch, "low%d%s" % (i, lossy_ext))
        ff("-i", src, *lossy_codec, "-b:a", "128k", "-map_metadata", "0", low)
        fake = os.path.join(fakedir, "0%d Track %d.flac" % (i, i))
        ff("-i", low, "-map_metadata", "0", "-c:a", "flac",
           "-sample_fmt", "s16", fake)
        add("5", "B", fake, made_from=lossy_codec[1] + " 128k")
    shutil.rmtree(scratch, ignore_errors=True)

    # 6a -- 16 bits of audio in a 24-bit container
    p = os.path.join(A, "Lossless", "Padded", "01 Padded.flac")
    src16 = os.path.join(base, "_src16.flac")
    noise(src16, seed=61, extra=["-sample_fmt", "s16"])
    os.makedirs(os.path.dirname(p), exist_ok=True)
    ff("-i", src16, "-c:a", "flac", "-sample_fmt", "s32", p)
    add("6a", "A", p, container_bits=24, real_bits=16)
    # 6b -- 44.1 kHz audio resampled to 96 kHz: nothing above 22.05 kHz
    p = os.path.join(A, "Lossless", "Upsampled", "01 Upsampled.flac")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    ff("-i", src16, "-af", "aresample=96000", "-c:a", "flac",
       "-sample_fmt", "s32", p)
    add("6b", "A", p, rate=96000, real_bandwidth=22050)
    os.remove(src16)

    # 7 -- formats outside today's scan list
    fmt_dir = os.path.join(A, "Formats")
    wanted = [
        ("01 Windows Media.wma", "wmav2", ["-c:a", "wmav2", "-b:a", "128k"]),
        ("02 Raw AAC.aac", "aac", ["-c:a", "aac", "-b:a", "128k",
                                   "-f", "adts"]),
        ("03 Matroska.mka", "flac", ["-c:a", "flac", "-f", "matroska"]),
        ("04 True Audio.tta", "tta", ["-c:a", "tta"]),
        ("05 WavPack.wv", "wavpack", ["-c:a", "wavpack"]),
        ("06 MPEG Layer 2.mp2", "mp2", ["-c:a", "mp2", "-b:a", "192k"]),
    ]
    for n, (name, codec, args) in enumerate(wanted, 1):
        if codec not in enc:
            skipped["7:" + name] = "ffmpeg has no %s encoder" % codec
            continue
        p = os.path.join(fmt_dir, name)
        noise(p, seed=70 + n, extra=args)
        add("7", "A", p)
    for ext in (".shn", ".mpc"):
        skipped["7:" + ext] = "ffmpeg cannot encode %s" % ext

    # 8 -- AAC and ALAC in .m4a, as iTunes leaves them
    itunes = os.path.join(A, "Formats", "iTunes")
    p = os.path.join(itunes, "01 AAC.m4a")
    noise(p, seed=81, extra=["-c:a", "aac", "-b:a", "256k"])
    add("8", "A", p, expect={"01 AAC.m4a": "Lossy"})
    p = os.path.join(itunes, "02 ALAC.m4a")
    noise(p, seed=82, extra=["-c:a", "alac", "-sample_fmt", "s16p"])
    add("8", "A", p, expect={"01 AAC.m4a": "Lossy", "02 ALAC.m4a": "Redbook"})

    # 9 -- one relative path, two drives, different music
    shared = os.path.join("Music", "Shared Path", "Same Name", "01 Track.flac")
    for drive, seed in (("A", 91), ("B", 92)):
        p = os.path.join(drives[drive], shared)
        noise(p, seed=seed, extra=["-sample_fmt", "s16"],
              tags={"TITLE": "Same Name", "ALBUM": "Same Name"})
        add("9", drive, p)
    # a sidecar on drive B only: it must never attach to drive A's release
    cover = os.path.join(B, os.path.dirname(shared), "cover.jpg")
    with open(cover, "wb") as fh:
        fh.write(b"\xff\xd8\xff\xe0" + b"\0" * 60)
    cases["9"]["info"]["sidecar"] = rel("B", cover)[1]   # on drive B

    # 10 -- drive B's copy of an album has a bonus track
    bonus_a = os.path.join(A, "Music", ARTIST, "Bonus Album")
    bonus_b = os.path.join(B, "Music", ARTIST, "Bonus Album (Deluxe)")
    for i in (1, 2):
        p = os.path.join(bonus_a, "0%d Song.flac" % i)
        noise(p, seed=100 + i, extra=["-sample_fmt", "s16"],
              tags={"TITLE": "Song %d" % i, "ALBUM": "Bonus Album"})
        add("10", "A", p)
        q = os.path.join(bonus_b, "0%d Song.flac" % i)
        copy(p, q)
        add("10", "B", q)
    q = os.path.join(bonus_b, "03 Bonus.flac")
    noise(q, seed=103, extra=["-sample_fmt", "s16"],
          tags={"TITLE": "Bonus", "ALBUM": "Bonus Album"})
    add("10", "B", q, superset="B", subset="A")

    # 11 -- a FLAC cut off part-way, as a failing copy leaves it
    p = os.path.join(A, "Broken", "01 Truncated.flac")
    noise(p, seed=111, extra=["-sample_fmt", "s16"])
    full = os.path.getsize(p)
    with open(p, "r+b") as fh:
        fh.truncate(int(full * 0.4))
    add("11", "A", p, full_size=full)

    # 12 -- things that are not loose audio
    other = os.path.join(A, "Other")
    os.makedirs(other, exist_ok=True)
    zpath = os.path.join(other, "Zipped Album.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
        z.write(originals[0], "Zipped Album/01 Track 1.flac")
    add("12", "A", zpath, kind="archive")
    iso = os.path.join(other, "Disc Image.iso")
    with open(iso, "wb") as fh:
        fh.write(b"\0" * 0x8001 + b"CD001" + b"\0" * (65536 - 0x8006))
    add("12", "A", iso, kind="container")
    mkv = os.path.join(other, "Concert.mkv")
    if "mpeg4" in enc:
        ff("-f", "lavfi", "-i", "testsrc=size=64x48:rate=5:duration=1",
           "-f", "lavfi", "-i", "sine=frequency=330:duration=1",
           "-c:v", "mpeg4", "-c:a", "flac", "-shortest", mkv)
        add("12", "A", mkv, kind="video")
    else:
        skipped["12:mkv"] = "ffmpeg has no mpeg4 encoder"
    # a FLAC whose name has lost its extension, for census --sniff
    lost = os.path.join(other, "Track Without Extension")
    copy(originals[0], lost)
    cases["12"]["info"]["mislabelled"] = rel("A", lost)[1]

    # 13 -- operating-system junk
    apple = os.path.join(album_a, "._01 Track 1.flac")
    with open(apple, "wb") as fh:
        fh.write(b"\x00\x05\x16\x07" + b"\x00\x02\x00\x00" + b"\0" * 4088)
    add("13", "A", apple)
    for name, body in ((".DS_Store", b"\0\0\0\1Bud1" + b"\0" * 100),
                       (os.path.join("Music", "Thumbs.db"), b"\xd0\xcf\x11\xe0"),
                       (os.path.join("Music", "desktop.ini"),
                        b"[.ShellClassInfo]\r\n")):
        p = os.path.join(A, name)
        with open(p, "wb") as fh:
            fh.write(body)
        add("13", "A", p)
    # a recycle bin holding a deleted track: listed as a folder, not walked
    binned = os.path.join(A, "$RECYCLE.BIN", "S-1-5-21", "$R0AB12C.flac")
    copy(originals[1], binned)
    cases["13"]["info"]["junk_dir"] = rel(
        "A", os.path.join(A, "$RECYCLE.BIN"))[1]

    # 14 -- names other filesystems reject, or store differently
    # each with its own audio, so none is a duplicate of another and the
    # plan has to place every one of these names
    names = os.path.join(B, "Names")
    attempts = [
        ("illegal_chars", os.path.join(names, "AC:DC", "What?.flac")),
        ("nfd", os.path.join(names, unicodedata.normalize("NFD", "Café"),
                             "01 Track.flac")),
        ("case_lower", os.path.join(names, "bach", "01 Track.flac")),
        ("case_upper", os.path.join(names, "Bach", "01 Track.flac")),
    ]
    for n, (label, p) in enumerate(attempts):
        seed_file = os.path.join(base, "_name_seed.flac")
        noise(seed_file, seed=141 + n, seconds=1, extra=["-sample_fmt", "s16"])
        try:
            if os.path.exists(p):
                # the filesystem folded this name onto one already made
                raise OSError("name collides on this filesystem")
            copy(seed_file, p)
            add("14", "B", p, **{label: rel("B", p)[1]})
        except OSError as e:
            skipped["14:" + label] = "this filesystem refused it: %s" % e
        os.remove(seed_file)

    # 15 -- DSD, which ffmpeg can read but not write
    dsd = os.path.join(A, "DSD")
    os.makedirs(dsd, exist_ok=True)
    for name, rate, secs in (("01 DSD64.dsf", DSD64, 0.2),
                             ("02 DSD512.dsf", DSD512, 0.05)):
        p = os.path.join(dsd, name)
        write_dsf(p, rate=rate, seconds=secs)
        add("15", "A", p, **{name: rate})

    return {"base": base, "drives": drives, "cases": cases,
            "skipped": skipped, "lossy_ext": lossy_ext}


def path_of(made, ref):
    """(drive, relpath) -> absolute path."""
    drive, relpath = ref
    return os.path.join(made["drives"][drive], *relpath.split("/"))


if __name__ == "__main__":
    out = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "messy-drives")
    os.makedirs(out, exist_ok=True)
    made = build(out)
    n = sum(len(c["files"]) for c in made["cases"].values())
    print("built %d files across drives A and B under %s" % (n, out))
    for case in sorted(made["cases"], key=lambda c: (int(c.rstrip("ab")), c)):
        print("  case %-3s %d files" % (case, len(made["cases"][case]["files"])))
    for what, why in sorted(made["skipped"].items()):
        print("  skipped %s: %s" % (what, why))
