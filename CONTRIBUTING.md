# Contributing

Patches welcome. This document exists mainly so you do not spend an evening
on something that will be turned down for a reason you could not have
guessed.

## The five rules a patch cannot break

These are not style preferences. Each one has caught a real bug, and a change
that violates one will be declined however good it otherwise is.

1. **Read-only with respect to someone's music.** Nothing is moved, renamed
   or retagged outside `cratedigger tags`, which is opt-in per run, backs up
   every tag before writing and has a verified undo. No other code path may
   open an audio file for writing. If a feature seems to need one, say so in
   an issue first.
2. **A wrong answer is worse than none.** Extraction declines rather than
   guesses. Anything uncertain carries a `confidence` and a `source`. A patch
   that raises a hit rate by loosening a guard is a regression, not an
   improvement — the duplicate finder nearly shipped a script that would have
   deleted thirteen discs of a box set because they shared a title.
3. **No silent overwrites.** External sources produce decision sheets. A
   person rules, the ruling is stored with its citation, and it outranks
   inference.
4. **Everything generated is disposable.** Only `vocab/` is irreplaceable.
   Output directories must be safe to delete at any moment.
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
- **Not cloud.** Local-first; the panel binds to localhost by design.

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
