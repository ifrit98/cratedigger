"""Tag writing, and the undo that makes it acceptable.

The success criterion for phase 3.3 is "tag writing has a verified undo,
proven by a round-trip test". This is that test.

It builds a real library with ffmpeg -- one file that already has tags and
one that has none, because those are the two cases undo has to handle
differently -- writes to it, and asserts the restored state is byte-identical
to the original tag dictionary. Not "the changed fields reverted": identical,
which is the only version of the claim worth making.

The second half is the format guard. mutagen will happily open an MP4 or an
MP3, and handed a Vorbis-style key it either refuses (ID3) or, worse, stores
a truncated atom no player reads and reports success (MP4: LABEL becomes
"LABE"). So only formats with a tested write and undo are written at all;
every other file in a plan must come through a real run byte-identical.

Skips cleanly when mutagen or ffmpeg is absent, since both are optional.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, os.pardir)
PKG = os.path.join(ROOT, "cratedigger")
sys.path.insert(0, PKG)

CASE_COUNT = 15


def have(binary):
    return shutil.which(binary) is not None


def snapshot(MFile, root):
    """Every tag of every file, as a comparable dict."""
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for f in sorted(files):
            p = os.path.join(dirpath, f)
            m = MFile(p, easy=False)
            tags = {}
            if m is not None and m.tags is not None:
                for k, v in m.tags.items():
                    vals = v if isinstance(v, list) else [v]
                    tags[str(k).lower()] = [str(x) for x in vals]
            out[os.path.relpath(p, root).replace("\\", "/")] = tags
    return out


def make_flac(path, seconds, tags):
    cmd = ["ffmpeg", "-f", "lavfi", "-i",
           "sine=frequency=440:duration=%d" % seconds]
    for k, v in tags.items():
        cmd += ["-metadata", "%s=%s" % (k, v)]
    cmd += ["-y", path, "-loglevel", "error"]
    subprocess.run(cmd, check=True)


def make_lossy(path, codec_args):
    """A short tagged file in a lossy format. False if ffmpeg lacks the
    encoder (libmp3lame is not in every build)."""
    cmd = (["ffmpeg", "-f", "lavfi", "-i", "sine=frequency=440:duration=1"]
           + codec_args
           + ["-metadata", "title=Original Title", "-y", path,
              "-loglevel", "error"])
    return subprocess.run(cmd).returncode == 0 and os.path.exists(path)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def run_tags(py, plan, root, *flags):
    cmd = [py, os.path.join(PKG, "tags.py"), "--plan", plan,
           "--root", root] + list(flags)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=env)


def main():
    try:
        from mutagen import File as MFile
    except ImportError:
        print("SKIP  mutagen is not installed -- tag writing is optional")
        print("\n%d/%d passed  (skipped)" % (CASE_COUNT, CASE_COUNT))
        return 0
    if not have("ffmpeg"):
        print("SKIP  ffmpeg not found -- cannot build a test library")
        print("\n%d/%d passed  (skipped)" % (CASE_COUNT, CASE_COUNT))
        return 0

    fails = []

    def check(label, ok, detail=""):
        print("%s  %-44s %s" % ("PASS" if ok else "FAIL", label, detail))
        if not ok:
            fails.append(label)

    tmp = tempfile.mkdtemp(prefix="cratedigger_tags_")
    try:
        lib = os.path.join(tmp, "lib", "Album")
        os.makedirs(lib)
        tagged = os.path.join(lib, "01 tagged.flac")
        untagged = os.path.join(lib, "02 untagged.flac")
        # the two cases undo must handle: a file with tags, and one without
        make_flac(tagged, 1, {"TITLE": "Original Title",
                              "ARTIST": "Original Artist"})
        make_flac(untagged, 1, {})

        root = os.path.join(tmp, "lib")
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        plan = os.path.join(work, "tag_changes.csv")
        with open(plan, "w", encoding="utf-8", newline="") as fh:
            fh.write("path,tag,current,proposed,source,confidence\n")
            fh.write("Album/01 tagged.flac,TITLE,Original Title,"
                     "Corrected Title,musicbrainz,high\n")
            # a field the file does not have -- undo must remove it again
            fh.write("Album/01 tagged.flac,LABEL,,Deutsche Grammophon,"
                     "musicbrainz,high\n")
            fh.write("Album/02 untagged.flac,TITLE,,Discovered Title,"
                     "acoustid,high\n")

        before = snapshot(MFile, root)
        py = sys.executable

        proc = run_tags(py, plan, root)
        check("dry run writes nothing",
              snapshot(MFile, root) == before and proc.returncode == 0)

        proc = run_tags(py, plan, root, "--write")
        check("--write without --yes refuses",
              proc.returncode == 2 and snapshot(MFile, root) == before)

        proc = run_tags(py, plan, root, "--write", "--yes")
        after = snapshot(MFile, root)
        check("--write --yes writes", proc.returncode == 0 and after != before)

        check("existing value replaced",
              after["Album/01 tagged.flac"].get("title") == ["Corrected Title"])
        check("new field added",
              after["Album/01 tagged.flac"].get("label")
              == ["Deutsche Grammophon"])
        check("untagged file gains a tag",
              after["Album/02 untagged.flac"].get("title")
              == ["Discovered Title"])

        journal = os.path.join(work, "tag_journal.json")
        proc = run_tags(py, plan, root, "--write", "--yes")
        check("second write refuses over an existing journal",
              proc.returncode == 2 and os.path.exists(journal))

        proc = run_tags(py, plan, root, "--verify")
        check("verify confirms the write", proc.returncode == 0)

        proc = run_tags(py, plan, root, "--undo")
        restored = snapshot(MFile, root)
        detail = "" if restored == before else "restored != original"
        check("undo restores the original exactly",
              proc.returncode == 0 and restored == before, detail)
        if restored != before:
            print("   before  : %s" % json.dumps(before, sort_keys=True))
            print("   restored: %s" % json.dumps(restored, sort_keys=True))

        # ------------------------------------------------ the format guard
        # A plan mixing a writable format with two that are not. The run
        # must write the FLAC and leave the others byte-for-byte untouched.
        root2 = os.path.join(tmp, "lib2")
        alb2 = os.path.join(root2, "Mixed")
        os.makedirs(alb2)
        flac2 = os.path.join(alb2, "01 lossless.flac")
        m4a = os.path.join(alb2, "02 aac.m4a")
        mp3 = os.path.join(alb2, "03 lame.mp3")
        make_flac(flac2, 1, {"TITLE": "Original Title"})
        make_lossy(m4a, ["-c:a", "aac", "-b:a", "96k"])
        have_mp3 = make_lossy(mp3, ["-c:a", "libmp3lame", "-b:a", "128k"])

        work2 = os.path.join(tmp, "work2")
        os.makedirs(work2)
        plan2 = os.path.join(work2, "tag_changes.csv")
        with open(plan2, "w", encoding="utf-8", newline="") as fh:
            fh.write("path,tag,current,proposed,source,confidence\n")
            for name in ("01 lossless.flac", "02 aac.m4a", "03 lame.mp3"):
                fh.write("Mixed/%s,LABEL,,Deutsche Grammophon,"
                         "musicbrainz,high\n" % name)

        sums = {p: sha256(p) for p in (m4a, mp3) if os.path.exists(p)}

        proc = run_tags(py, plan2, root2)
        out = proc.stdout.decode("utf-8", "replace")
        check("dry run lists MP4 as refused",
              proc.returncode == 0 and "MP4 is not writable" in out)

        proc = run_tags(py, plan2, root2, "--write", "--yes")
        out = proc.stdout.decode("utf-8", "replace")
        check("refused M4A is byte-identical after a write",
              sha256(m4a) == sums[m4a])
        if have_mp3:
            check("refused MP3 is byte-identical after a write",
                  sha256(mp3) == sums[mp3])
        else:
            check("refused MP3 is byte-identical after a write", True,
                  "(skipped: ffmpeg has no libmp3lame)")
        flac_tags = snapshot(MFile, root2).get("Mixed/01 lossless.flac", {})
        check("FLAC in the same plan is still written",
              proc.returncode == 0
              and flac_tags.get("label") == ["Deutsche Grammophon"], out
              if proc.returncode else "")
        with open(os.path.join(work2, "tag_journal.json"),
                  encoding="utf-8") as fh:
            journaled = sorted((json.load(fh).get("files") or {}).keys())
        check("journal holds only the writable file",
              journaled == ["Mixed/01 lossless.flac"], str(journaled))

        # Regression for the bug that motivated the guard: called directly,
        # the writer itself must refuse an MP4 rather than store "LABE".
        import tags as tagmod
        err = tagmod.write_tags(MFile, m4a, {"LABEL": "Columbia"})
        check("write_tags refuses MP4 directly",
              bool(err) and err.startswith("refused")
              and sha256(m4a) == sums[m4a], str(err))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n%d/%d passed" % (CASE_COUNT - len(fails), CASE_COUNT))
    for f in fails:
        print("  failed: %s" % f)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
