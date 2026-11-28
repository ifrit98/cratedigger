# Contributing

Patches welcome. This document exists mainly so you do not spend an evening
on something that will be turned down for a reason you could not have
guessed.

## The five rules a patch cannot break

These are not style preferences. Each one has caught a real bug, and a change
that violates one will be declined however good it otherwise is.

1. **Read-only with respect to someone's music, except on copy volumes.**
   - A source volume (a drive cratedigger reads music from) is never
     written. Nothing on it is opened for writing, moved, renamed, retagged
     or deleted.
   - Music, video and library files are written only to registered copy
     volumes: role `primary`, `video`, `essentials` or `card` (the NAS
     Music library, the NAS Video share, the essentials drive, cards). They
     are written only from a plan a person has reviewed, run with an
     explicit `--execute`, and through the one write guard (`guard.py`).
     Backup, scratch and unregistered volumes never receive them.
   - Video goes only to the `video` volume, and only the video a person
     selected for that plan, into the library they chose (Concerts,
     Movies, TV or Documentaries), with its original folder and file
     names, changed only where SMB can't store them, as for music, and
     every change logged. Video not selected is skipped and listed, so a
     later plan can take it.
   - cratedigger's own files (the output folder, the restore record folders)
     go on a drive it is not reading music from, never on a source, backup
     or scratch volume.
   - A write creates a new file under a temporary name, checks it, then
     renames it into place. An existing file is never overwritten, and
     nothing is deleted except a pass's own temporary files.
   - A file on a copy volume that a reviewed repair plan names as damaged
     is moved, never deleted, into `.cratedigger/quarantine/<run>/` on
     that volume, and only while it still has the bytes the plan was made
     from. The ledger and logs cratedigger keeps on a copy volume are
     append-only.
   - No code path opens an existing audio file for writing except
     `cratedigger tags`. It is opt-in per run, backs up every tag before
     writing and has a verified undo; on registered drives it writes to copy
     volumes only.
   - If a feature seems to need anything else, say so in an issue first.
2. **A wrong answer is worse than none.** Extraction declines rather than
   guesses. Anything uncertain carries a `confidence` and a `source`. A patch
   that raises a hit rate by loosening a guard is a regression, not an
   improvement — the duplicate finder nearly shipped a script that would have
   deleted thirteen discs of a box set because they shared a title.
3. **No silent overwrites.** External sources produce decision sheets. A
   person rules, the ruling is stored with its citation, and it outranks
   inference.
4. **Everything generated is disposable, except the restore record.**
   Output directories must be safe to delete at any moment. Only `vocab/`
   and the restore record are irreplaceable. The restore record is each
   plan run's CSV sheets and `plan.json`, which map every copied file back to
   its source drive and path, with checksums.
   - It is written once and never edited by the tool.
   - It lives outside the output folder, in every record folder configured,
     each copy with a checksum list that is checked after writing.
   - A copy pass also writes it to the copy volume beside the library (so the
     NAS backup holds it too) before it copies any music.
   - No pass copies music unless the record is intact in at least two places
     on different drives. `clean` never touches it.
5. **Zero install.** Standard library only. Anything needing a binary or an
   API key is optional, behind a flag, and degrades to current behaviour when
   absent. `mutagen` is the single optional dependency and `tags` refuses to
   run without it rather than falling back to something more dangerous.

## Non-goals

Stated because each is a plausible-sounding trap, and each has been proposed:

- **Not a player.** Playlists go to foobar2000, VLC, a DAP.
- **Not a tagger by default.** Tag writing is opt-in, never the default.
- **Not a downloader.**
- **Not a beets competitor** on catalogue matching. Different problem.
- **Not cloud.** Local-first. The panel, which runs commands, binds to
  localhost by design. The NAS service (M10) is the one exception: it
  listens on the NAS's network interfaces, set explicitly in its compose
  file (the code's default is localhost). It is read-only and has no
  login, so it serves the catalogue and status pages only, never audio
  or other files from the library; its play links open Navidrome.

See [docs/PRD.md](docs/PRD.md) for who this is for and why the scope is drawn
where it is.

## Running the tests

```bash
python tests/run_tests.py            # everything
python tests/run_tests.py dates      # one suite
```

Stdlib only — no pytest, no runner to install. The zero-install property
applies to the tests too.

CI runs the same script on Windows, macOS and Linux across Python 3.8–3.12,
with `ffmpeg` and `mutagen` installed so the suites that need them run rather
than skip. If your change passes locally on one platform, that is roughly a
third of the evidence.

Two constraints the `test_portability` suite enforces automatically, both
because they have regressed here before:

- every module must parse against the **3.8** grammar
- no module may contain a hardcoded drive letter

## Writing a test

Most existing cases encode a bug that actually happened, which is why several
read oddly — `26-2` is a Coltrane composition that a track-number stripper
reduced to `2`, and the two-letter key `om` matched inside
`C-om-plete Copenhagen` and dated that concert to the wrong session. Prefer
the same style: a case that fails before your fix and passes after.

The negatives matter more than the positives. A test proving the tool
*declines* to guess is worth more than one proving it guesses correctly.

## Touching `vocab/`

The data files have mixed provenance and are not all relicensable — see
[LICENSE](LICENSE) for the file-by-file breakdown. Before adding or editing
an entry:

- give it a `source` and a `confidence`, like its neighbours
- do not paste in a block of someone else's discography. Facts are fine;
  a compilation is theirs.
- MusicBrainz-derived data is CC0 and unrestricted; the David Wild extract is
  not, and is published here with his informal permission and attribution

## Pull requests

Small and single-purpose is much easier to accept than large and mixed.
Explain *why* in the description — the code says what. If your change alters
a measured number in the PRD, re-measure it and say so rather than leaving
the old figure standing.
