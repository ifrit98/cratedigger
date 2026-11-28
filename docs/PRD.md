# cratedigger — product requirements

*Finding the order in a pile of records.*

Status: working tool. The single-artist path is complete; the general path is
behind. This document is the plan to close that gap, and what "done" means at
each step.

---

## 1. The problem

A folder tree expresses exactly one hierarchy. A serious music collection
needs several at once — composer, work, session date, rating, quality tier,
provenance — and the folder names give the strain away:

```
BANGERS/            a rating
Classical 24/       a technical quality tier
Mozart/             a composer
Jazz/               a genre
```

The consequence is duplication: to find a recording both by "things I love"
and by "Mozart", it has to exist twice. On the reference drive that accounted
for **65.7 GB** of byte-identical copies.

Existing tools do not solve this. They solve a different problem — making
files match a catalogue — and they solve it by **writing to your files**.

## 2. Who this is for

**Primary: the archivist-collector.** A large, messy, partly-unofficial
classical or jazz collection. Bootlegs, broadcasts, alternate takes, seven
recordings of the same symphony. They have opinions about provenance and will
not let an automatic tool loose on a 400 GB archive.

**Secondary: the professional cataloguer.** Labels, radio stations, estates,
private collections. Cataloguing is billable work; the tool makes one person
able to do it.

**Explicitly not:** the listener who wants tidy tags on a 2,000-file pop
library. beets and Picard serve them well and this will not do it better.

## 3. Jobs to be done

| | |
|---|---|
| J1 | "Show me my collection in an order the folders cannot express." |
| J2 | "Tell me what I actually have, and where it disagrees with itself." |
| J3 | "Reconcile it against authoritative sources without trusting them blindly." |
| J4 | "Do not touch my files." |
| J5 | "Let me hear it — put a playlist in the player I already use." |

## 4. Non-goals

Stated because each is a plausible-sounding trap:

- **Not a player.** Playlists go to foobar2000, VLC, a DAP. Roon owns this.
- **Not a tagger by default.** Tag writing is a Phase 3 opt-in with backup
  and undo, never the default posture.
- **Not a downloader or acquirer.**
- **Not a beets competitor** on catalogue matching. Different problem.
- **Not cloud.** Local-first. The panel, which runs commands, binds to
  localhost by design. The NAS service (M10) is the one exception: it
  listens on the NAS's network interfaces, set explicitly in its compose
  file (the code's default is localhost). It is read-only and has no
  login, so it serves the catalogue and status pages only, never audio
  or other files from the library; its play links open Navidrome.
- **Not a general database front-end.** The facets are opinionated because
  the domain is.

## 5. Principles

Load-bearing, not decorative — several have already caught real bugs.

1. **Read-only with respect to your music.** Nothing on a source drive is
   moved, renamed, retagged or deleted. Consolidation writes only to
   registered copy volumes (the NAS Music library and Video share, the
   essentials drive, cards), from a plan you have reviewed, run with
   `--execute`, and never overwrites or deletes a file. Video is copied
   only as you select it, plan by plan, with its original names, changed
   only where SMB can't store them. A damaged copy a reviewed repair plan replaces is
   moved into quarantine on the same volume, never deleted. Tag writing
   stays opt-in. The audit verifies every path it claims;
   it never modifies one.
2. **A wrong answer is worse than none.** Extraction declines rather than
   guesses. Anything uncertain carries a confidence and a source.
3. **No silent overwrites.** External sources produce decision sheets. A
   person rules; the ruling is stored with its citation and outranks
   inference.
4. **Everything generated is disposable, except the restore record.** Only
   `vocab/` and the restore record are irreplaceable. The restore record
   maps every copied file back to its source; it is written once and kept in
   at least two places on different drives, outside the output folder.
5. **Inspectable by default.** Artifacts are text a human can read, diff and
   grep.
6. **Zero install.** Standard library only. Anything needing a binary or an
   API key is optional and behind a flag.

## 6. Current state

| | |
|---|---|
| **Artist path** | complete: session model, 11 view splines, browser with reconciliation, audit at 0 HIGH, reconciled against David Wild and MusicBrainz |
| **General path** | model and playlists work; **no browser**, no reconciliation, no duplicate UI |
| **Scale proven** | 3,398 tracks end to end; 90,159 walked and playlisted via the fast path |
| **Tests** | 203 cases, 9 suites: dates, sessions, credits, incremental scan, portability, tags, export, fingerprint, artist profile |
| **Docs** | 9 documents, ~1,900 lines |

Measured on the reference archive of 3,398 tracks:

```
manifest    4.33 MB    1,338 B/track       json load  0.03 s
probe       2.76 MB      852 B/track       in memory  3,184 B/track
browser     0.64 MB      198 B/track
scan          64 s full   ->   0.3 s incremental
```

---

## 7. Roadmap

### Phase 1 — make the general path first-class

The mixed library is the general case; artist mode is the specialism. Today
that is backwards.

**1.1 Incremental scan — DONE**
Reuse a file whose path, size and mtime are unchanged. 64 s → 0.3 s, output
byte-identical to a full scan, reuse refused across roots.

**1.2 Widen the tests — DONE**
76 cases. Found four real bugs on the first run, including a track-number
stripper that reduced the composition `26-2` to `2`.

**1.3 General-mode browser — DONE**

`coltrane_app.py` is roughly 90% artist-agnostic; the compaction step and the
facet list are the artist-specific parts.

- extract a shared browser core: facet engine, timeline, table, search,
  m3u8 export, decision storage
- artist mode contributes: session date, lineup, personnel, provenance,
  authority
- general mode contributes: work, composer, catalogue number, quality tier,
  source medium, duplicate cluster
- add a `by-work` view: every recording of a piece side by side, which is the
  general-path equivalent of the chronology spine
- `cratedigger browse` stops refusing general mode

**Done when:** a mixed library opens in the browser, `by-work` shows all
recordings of a piece together, and the artist browser is unchanged in
behaviour (verified by hashing its payload before and after).

**1.4 Reconciliation for the general path — DONE**

Reuse the validated-match machinery already proven in `coltrane_mb.py`: a
candidate release must overlap our tracklist in **both** directions, and
session facts are computed only from overlapping tracks.

Shipped as `general_mb.py`. One assumption from the plan above did not
survive contact with the data: **album artist is not usable as a match key.**
Measured on the manifest, all 314 releases have complete durations, 87 have
an album artist, and 1 has a MusicBrainz album id. So matching validates on
the **duration sequence** alone — 70% of tracks pairing within 5 seconds —
and treats title and artist purely as search terms.

- populates recording date, label, catalogue number and **per-recording work
  ids**, which is the stable identity fragmentation actually needs
- emits `mb_conflicts.csv` in the decision-sheet shape, nothing applied
- `vocab/general_mb_works.json` records which releases share a work

Three lessons came out of measuring rather than assuming:

1. **A throttle is not a negative result.** Six of seven early "misses" were
   503s cached permanently as "no match". Transient failures are now kept out
   of the cache so the next run retries them.
2. **Folder titles need cleaning before they are queries.** `BACH -
   Brandenburg Concerti CD1` returns nothing; `Brandenburg Concerti` scores
   100.
3. **A track count out-filters a title score.** `tracks:19` reduced eight
   plausible candidates to one, and prefiltering on the count reported in
   search results cut the call budget per release from ~36 to under 10.

**Done:** a classical release with useless tags gets work identity and a
recording date with citations, and a wrong performance is refused rather than
guessed — which is why the hit rate is a fifth rather than everything.

**1.5 Cross-platform CI — DONE**
`.github/workflows/ci.yml`: Python 3.8–3.12 on Windows, macOS and Linux with
`ffmpeg` installed, running `tests/run_tests.py`, plus a Linux job that
imports every module and `--help`s every entry point — because the failures
most likely to hit a non-Windows user are import-time.

A `test_portability` suite makes the same guarantee locally: every module is
parsed against the 3.8 grammar, and no module may carry a hardcoded drive
letter (a regression that has happened twice here).

**The platform question is open, and deliberately notated rather than
answered** — see [platform.md](platform.md). CI proves the code *runs* on
three platforms; it does not prove the tool is *good* on them. The folder
picker is modelled on drive letters, and no non-Windows playlist consumer has
been tested. The honest claim is "runs everywhere, proven on Windows."

### Phase 2 — identify files by content

The unlock for "point at a folder and it works".

**2.1 AcoustID / Chromaprint, behind a flag — DONE, measured (full library)**

Identify a track by its audio rather than its filename. This is what makes a
library with garbage names tractable, and it is what beets and Picard already
use.

- costs the zero-install property: needs the `fpcalc` binary and an API key
- therefore **strictly optional** — a plugin, never a hard dependency, and it
  degrades to current behaviour when absent
- `cratedigger fingerprint` populates a cache keyed by path + size + mtime,
  the same reuse discipline as the scan

Shipped as `fingerprint.py`, wired in as `cratedigger fingerprint`. Stage 1
(`fpcalc`, local, no key, no network) is verified end to end: Chromaprint
1.6.1 installed, real files fingerprinted, cache reuse confirmed.

**Stage 2 ran against the live service on 31 Aug 2026** with a working
application key. Two earlier keys were refused; both were *user* API keys,
the string the site hands you on sign-in. `/v2/lookup` takes `client`, which
is an application key and exists only after registering an application at
<https://acoustid.org/new-application>. The error is identical for both,
which is the whole trap — the account gives you the wrong one unprompted.

Reaching the network first exposed four defects that no local testing had,
all now fixed and covered by `tests/test_fingerprint.py`: a refused key
reported as a busy server and retried three times per file; a join that
matched nothing because `apply.py` assumed tracks are nested under their
release when the artist archive keeps them flat; five CLI subcommands that
never dispatched (`func=` where the dispatcher reads `fn`, so `--help`
passed them all); and `apply --tags` writing the plan only when it had rows,
leaving the previous run's plan on disk looking current.

**The measurement.** The earlier 128-track sample was superseded on 31 Aug
2026 by a full pass: all 3,620 audio files fingerprinted (280 turned out to
be unreadable — corrupt files or a stream fpcalc can't parse, unrelated to
this tool), 3,336 with a known title looked up against AcoustID:

| | count | share |
|---|---:|---:|
| exact title match | 2,497 | 74.9% |
| same tune, variant title | 293 | 8.8% |
| disagrees | 211 | 6.3% |
| no identification at all | 342 | 10.3% |
| **identified correctly (strict)** | **2,790** | **83.6%** |

This is the number to trust — 26x the earlier sample, and it clears 80%
without needing to adjudicate the disagreements in our favor. (A hand check
of the 211 disagreements still found the same pattern as before: some are
AcoustID being right where our own tags are wrong or generic — "Piste 2/3/4"
identified as "Vierd Blues" and "Equinox", "Untitled 90320" matched to
"Untitled Original 90320" — and some are real errors, like "Soultrane"
returned as "Russian Lullaby" at full confidence. Confidence score alone
does not distinguish the two, which is exactly why the overwrite guard and
review threshold exist rather than trusting the score outright.)

The 342 non-identifications follow the same pattern the smaller sample
showed: whole-LP-side rips, solos, spoken announcements, playalong
exercises, outtake reels and basement bootlegs — material with no
commercial release for AcoustID to have indexed. This archive is close to a
worst case for fingerprinting; a library of released albums would score
higher.

**Human decisions**, measured the same way — full-scale, on the untagged
scenario the criterion describes: **4.4%** need review (5,724 auto-applied
across title + recording-id fields, 264 held, all held on score rather than
disagreement). Against the archive as it actually stands, with existing
titles left in place, 1,585 of 4,447 proposals (35.6%) land in review — the
`would overwrite` guard doing its job, not a shortfall.

One bug worth recording: `--limit` rewrote the output file from only the
records processed before the break, silently discarding every fingerprint
past that point and turning a resume flag into a way to lose work.

**2.2 Confidence-scored auto-apply — DONE**

With fingerprints most matches become unambiguous.

- high confidence *and* corroboration → apply automatically, still recording
  the source and confidence
- anything contested → the existing decision sheet
- the threshold is configurable and defaults conservative

Shipped as `apply.py`. Measured on the classical manifest: **1,022 fields
applied, 75 held for review, 0 contested**, of which 452 are MusicBrainz work
ids. Idempotent — a second run finds nothing to do.

Two things the build taught:

- **MusicBrainz work ids needed their own field.** Proposed onto `work_id`
  they were 954 "would overwrite" rows that the guard correctly refused,
  which meant the fragmentation fix never landed. `musicbrainz_workid` is a
  different identity from our local grouping key, and is what Picard writes.
- **Display truncation reached the write path.** Values were stored from the
  60-character CSV column rather than the real value, silently truncating
  every work title longer than that. Caught by re-running apply and finding
  280 of 1,022 no longer matching what had just been written; idempotence is
  now a check, not an assumption.

Tag writing is planned but **not enabled**: `--tags` emits the full change
list and a backup of the current tags, and no code path opens an audio file
for writing. That belongs to 3.3.

**2.3 Duplicate resolution UI — DONE**

Shipped as `duplicates_app.py` / `cratedigger duplicates`. Clusters side by
side with path, quality and size, one copy preselected. Never deletes: it
emits a script, and the script is a dry run as written
(`$WhatIfPreference = $true` / `DRYRUN=1`) — verified by round-tripping an
actual folder through both states.

**The feature nearly shipped a catastrophe.** The largest cluster was
`Celibidache Volume 1: Symphonies` — 14 entries, 4.1 GB "reclaimable" —
which turned out to be the fourteen discs of one box set, grouped only
because they share a title. The page would have generated a script reducing
it to a single disc and called that a saving.

`same_title_review` means *"these share a title, look at them"*, never
*"these are copies"*. Low-confidence clusters now preselect nothing,
contribute nothing to the script, and say why. The honest figure for this
library is **9.0 GB across 25 verified clusters**, not the 20.8 GB the raw
list implies — the difference was entirely false positives, and it is the
strongest argument in the project for never wiring a deleter to a heuristic.

### Phase 3 — product surface

**3.1 Packaging — DONE, not yet on PyPI** — console entry point and
vocabulary as package data, so there is no clone step:
`pipx install git+https://github.com/ifrit98/cratedigger`.

The PyPI half was claimed here before it was true, and preparing the
open-source release caught it. The bare name `cratedigger` on PyPI belongs to
an unrelated Serato crate manager, so a reader following the old README would
have installed somebody else's software. The distribution is now
`cratedigger-cli`; the import package and the command stay `cratedigger`.
Publishing is a remaining step, and the criterion in section 8 should be
re-verified from PyPI once it is done rather than assumed to carry over.

**3.2 Panel as primary — DONE** — first-run wizard, progress surviving a
reload, vocabulary editing in the UI instead of raw JSON.

All three are in place, and the second turned out to be already true: job
state lives on the server and the client replays from the start of the run,
so a reload never lost anything. It is now verified rather than assumed.

The vocabulary editor is an HTTP endpoint that writes files, so the name is
never joined to a path. A name must appear in the listing the server itself
produced, which makes traversal impossible rather than merely unlikely —
`../../cli.py`, `..%2f..%2fcli.py` and `C:/Windows/win.ini` are all refused
because they are not in the list, not because a check caught them.

Tag writing is deliberately **not** armed from the panel. It can plan,
preview, verify and undo; writing stays a terminal command, because putting
a filesystem write behind a button in a web page is the ceremony 3.3 exists
to prevent.

The 3.1 package move had broken the panel outright — its stage table still
shelled out to `cratedigger.py` at the repo root, so every button would have
failed. Two further bugs surfaced only by driving it: the stage runner joined
`argv[0]` to the package directory, turning `-m` into a nonexistent path; and
saving vocabulary wrote CRLF on Windows, rewriting an LF file wholesale and
producing a diff of the entire discography for a one-line edit.

**3.3 Opt-in tag writing — DONE** — the most requested and most dangerous
feature. All four requirements are met and tested: opt-in per run (`--write`
is refused without `--yes`); a complete backup of *every* tag before any
write, flushed before the first file is opened; `--undo` restoring exactly;
and a dry run listing every field.

Shipped as `tags.py` / `cratedigger tags`, with `mutagen` as an optional
extra. It refuses to run without it rather than falling back to rewriting
whole files with ffmpeg.

Two design choices worth recording:

- **It decides nothing.** `apply --tags` writes the plan; `tags` executes it.
  The CSV is reviewable and row-deletable, so a human filter sits between
  inference and the filesystem by construction rather than by discipline.
- **A second write over an existing journal is refused.** It would overwrite
  the record of the original tags and leave undo restoring the wrong state —
  the failure mode where the safety net is what breaks.

`tests/test_tags.py` proves the round trip: a real ffmpeg-built library, one
tagged file and one untagged, restored state asserted **identical** to the
original. CI installs mutagen so it runs rather than skips.

**3.4 Shareable export — DONE** — a read-only static site of a collection,
no audio, for showing a catalogue to someone else. Shipped as `export.py` /
`cratedigger export`.

The design rule is *absent, not hidden*: the path column is overwritten, the
root key deleted, and the `<audio>` element cut from the file rather than
hidden by script, so "no audio" describes the bytes rather than the runtime.
The payload is audited before writing and the export refuses itself if a
drive letter, home directory or surviving path is found.

That audit paid for itself immediately. The first export **refused**, and not
over the path column — 28 *album titles* in the test library are rip paths
(`E:\APE\rip\Bareboim Bruckner CSO\CD01`), because whoever ripped those
discs tagged the album with the directory they ripped into. Blanking the path
column would have published every one. Path-shaped metadata is now reduced to
its last component; `AC/DC Live` survives, which is the case a naive
slash-split gets wrong.

`tests/test_export.py` covers it as a privacy guarantee rather than a code
review.

### Phase 4 — sustainability

The direct revenue path is poor: beets is free and entrenched, Picard is free
and official. Section 10 reordered these on provenance rather than on appeal:

1. **Open source — decided, doing it now.** The value is the artifact and the
   reputation. MIT code plus the LICENSE provenance note is already a
   defensible posture; nothing is owed before publishing.
2. **Services.** Archive cataloguing for labels, stations, estates. Lowest
   legal friction of the paid options — work-for-hire on a client's own
   archive redistributes nothing. Gated on **4.0**, because it is the artist
   path pointed at somebody else's collection.
3. **Hosted vocabulary.** A curated, versioned discography layer; engine free.
   **Blocked on one email.** 87% of the vocabulary is CC0 and unencumbered;
   the 221 KB that is not is the part worth paying for. Ask Wildmusic for
   permission before scoping anything here.
4. **Consumer app. Ruled out**, not merely least realistic. Loses to Roon on
   ecosystem, and section 2 already says this is not who the tool is for.

**4.0 Artist mode as a profile, not a fork — DONE**

Everything artist-specific is already data — `coltrane.py` loads
`vocab/artists/<slug>.json`, `artists --create` writes one, and both browsers
already share `browser_core`. What is left is naming and three genuine leaks.
Doing this is what turns "catalogue a client's archive" from a fork into a
config file, which is why it sits under sustainability rather than under
Phase 1.

- **Fix the shared-core leak, which is a bug.** `browser_core` hardcodes
  `coltrane.decisions.v1` as its localStorage key and
  `coltrane-date-decisions.json` / `coltrane-selection.m3u8` as download
  names. Two artist archives browsed on one machine therefore share a
  decision store and overwrite each other with no warning. All three become
  profile-derived.
- **Rename the eight artist-pipeline modules** `coltrane_*` → `artist_*`.
  They are already artist-agnostic in behaviour; only the names claim
  otherwise. `coltrane_wild.py` is the exception and keeps a source name —
  it scrapes one specific discography, and that *is* Coltrane-specific.
- **Unhardcode the two consumers.** `doctor.py` checks for `coltrane_*.py`,
  `coltrane_sessions.json` and `output-coltrane`; `export.py` imports
  `coltrane_app` by name for `--artist`. Both read the configured profile
  and output directory instead.
- **Prove it with a second artist**, end to end, on a real folder — profile,
  scan, build, browser — with no code edited between the two runs.

Deliberately *not* in scope: generalising the session tier. It has no general
equivalent, forcing one would be worse than keeping two shapes, and section 10
settles that the tier stays a specialism. This is about how it is *selected*.

**Done when:** a second artist's archive goes scan → browser with only a
profile added; the Coltrane browser payload hashes identically before and
after (the same guarantee 1.3 made); two archives open in one browser without
sharing decisions; and `doctor` reports correctly for a non-Coltrane project.

**All four met, on 10 Sep 2026.** A Bill Evans archive — a real library of
eight FLACs, a profile, nothing else — went scan → build → browser and came
out with `bill-evans.json`, `bill-evans-browser.html`, its own eras from its
own profile, and the Miles Davis folder correctly classified as a sideman
date. No package file was edited between that run and the Coltrane one. The
Coltrane manifest rebuilt **byte-identical** across 3,398 tracks, 546
releases and 115 sessions, and the browser payload hash held at
`57be0f02909e64ad`.

The scoping was right about the leak and wrong about the cause. The bigger
defect was in `cli.py`: `run()` forwarded `CRATEDIGGER_ARTIST` only if it was
*already* in the environment, so `init --artist "Bill Evans"` wrote the slug
to the config and **no stage ever saw it**. Every run silently loaded the
default profile. That, not the naming, is what made artist mode a fork in
practice — the profile mechanism had been built and then never connected.

Four more things surfaced only by running it:

- **Stages guessed their output directory** as `<package>/output-coltrane`,
  which is wrong for every project but the original. `CRATEDIGGER_OUTPUT` is
  now passed, the way `CRATEDIGGER_VOCAB` already was.
- **`artist_decisions` would have rejected a second artist's own export.** It
  required the schema to start with `coltrane-date-decisions`, and the
  browser now namespaces that string on the slug.
- **A malformed profile failed as a `TypeError`** from a module-level list
  comprehension. The profile is the entire interface for adding an artist, so
  it now names the file, the key, the index and what was expected.
- **The payload baseline had gone stale without anyone noticing** — it still
  held the 25 Aug hash while the 30 Aug apply run had legitimately moved the
  manifest. A hand-run procedure is not a guarantee, so the portable half of
  it is now `tests/test_artist_profile`, which runs in CI.

One field changed on purpose: the artist manifest's `schema` was
`coltrane-session-archive/1.0` and is now `artist-session-archive/1.0`. It
names the format, the way `build.py` says `faceted-music-library`; a Bill
Evans manifest declaring itself a Coltrane archive is the exact smell this
phase removed. Nothing reads the field.

---

## 8. Success criteria

| phase | measurable | status |
|---|---|---|
| 1 | a 90k mixed library goes scan → browser in under 30 min; browser interactive in under 3 s | met |
| 1 | audit reports 0 HIGH on both paths | met |
| 1 | CI green on three platforms and three Python versions | met — 9 jobs, 3.8–3.12 |
| 2 | ≥80% of an untagged, badly-named test folder identified correctly | met — 83.6% strict, n=3,336 (full library) |
| 2 | human decisions needed for <20% of tracks | met — 4.4% on an untagged folder, full library |
| 3 | install to first browser under 5 minutes for a non-developer | met — one `pipx install git+…`, verified from a clean venv; re-verify from PyPI when published |
| 3 | tag writing has a verified undo, proven by a round-trip test | met — `tests/test_tags.py`, run in CI |

Both phase-2 rows were measured on 31 Aug 2026 once a valid *application*
key was in hand, first on a 128-track sample and then, once fingerprinting
finished for the whole library, on all 3,336 tracks with a known title.
Both numbers held up at scale and both criteria pass: 83.6% identified
correctly, 4.4% needing a human, on an archive that is close to a worst
case for fingerprinting — mostly bootlegs, alternate takes, solos and
whole-LP-side rips, much of which was never commercially released and has no
AcoustID reference. A library of released albums would be expected to score
higher still. "Point at a folder and it works" is now measured, not just built.

Duration-based MusicBrainz matching, which *is* measured, reaches 16% on
classical. That is the ceiling without fingerprinting, and it is why 2.1
matters rather than being a nice-to-have.

## 9. Risks

| risk | mitigation |
|---|---|
| scope creep into a player | non-goals are explicit; playlists are the integration point |
| AcoustID breaks zero-install | strictly optional, flagged, degrades cleanly |
| vocabulary rot | it is data, versioned in git, with `confidence` and `source` per entry |
| Wild extract licensing | attributed in README and LICENSE; `--fetch` rebuilds from source |
| the general path stays second-class | Phase 1 exists entirely to prevent this |
| tag writing destroys someone's tags | backup, undo and dry-run are requirements, not features |

## 10. Resolved questions

The three questions this section carried were closed on 9 Sep 2026, by
reading the code rather than by argument. Two turned out to be largely
answered already; the third is the one that gates the business options.

**Does the artist path stay a specialism, or become a profile?**
**Both — it stays a specialism, selected by profile rather than by fork.**

The session tier genuinely has no general equivalent and forcing one would be
worse, so the tier stays. But nothing about it needs a separate codebase:
`coltrane.py` already loads `vocab/artists/<slug>.json`, `artists --create`
already writes one, and 1.3 already put both browsers on `browser_core`. What
remains is plumbing, and one of the leaks is a bug rather than a blemish —
`browser_core` hardcodes `coltrane.decisions.v1` as its localStorage key, so
two artist archives browsed on one machine share a decision store and collide
silently. Scoped as **Phase 4.0**.

This is not an aesthetic question. Services — the most realistic revenue
path — *is* the artist path run against someone else's archive. A fork you
hand-edit does not scale past your own hours; a profile makes an engagement
`artists --create` plus a sessions file.

**Is the panel or the CLI primary?** **The CLI, and the panel is an
onboarding and progress surface.** The code had already decided it: the
panel's stage table is 23 entries that shell out to `-m cratedigger`, every
flag that matters (`--limit`, `--key`, `--threshold`, `--write --yes`) is
unreachable from it, and the one dangerous operation is deliberately refused
there. That is the right shape for the archivist and for the cataloguer.

Reopen this only if hosted vocabulary happens, where the panel becomes the
natural place to browse and subscribe to a vocabulary layer. Deferring costs
nothing.

**Where is the line on vocabulary?** **At provenance, per file — and it is
already drawn, unevenly.** Measured:

| provenance | bytes | redistributable commercially |
|---|---:|---|
| MusicBrainz, CC0 — conductors, ensembles, both `_mb_cache`, `coltrane_mb_sessions`, `general_mb_works` | ~2.1 MB | yes, unrestricted |
| David Wild extract — `coltrane_wild_sessions.json` | 185 KB | **no** — the LICENSE says seek permission |
| Author's, reconciled against Wild — `coltrane_sessions`, `coltrane_personnel` | 36 KB | ambiguous, mixed provenance |

87% of the vocabulary is CC0 and unencumbered. The blocked 221 KB is the most
valuable part, which is the whole difficulty.

The consequences are asymmetric, and they reorder Phase 4:

- **Open source is clear today.** MIT code plus the LICENSE note is a
  defensible posture for an attributed personal-use extract. No action owed.
- **Hosted vocabulary is blocked on Wild specifically.** Two exits: ask
  Wildmusic for permission — one email, and a yes is a moat nobody else has —
  or sell only the CC0 layer plus the reconciliation itself. The
  `confidence` and `source` fields and the decision records are the author's
  work outright, and may be the honest product.
- **Services sidesteps the question entirely.** Work-for-hire on a client's
  archive produces their catalogue; nothing is redistributed.

---

## 11. Storage: does this need a database?

Asked at the right time, and the answer is **not yet, and then only as a
derived index** — never as the source of truth.

### Measured

| tracks | manifest | in memory | browser payload | JSON load |
|---|---|---|---|---|
| 3,398 (reference) | 4.3 MB | 10 MB | 0.64 MB | 0.03 s |
| 90,159 (measured library) | ~115 MB | ~0.27 GB | ~17 MB | ~0.7 s |
| 250,000 | ~319 MB | ~0.74 GB | ~47 MB | ~2.0 s |
| 1,000,000 | ~1.3 GB | ~2.97 GB | ~188 MB | ~8.1 s |

### What the numbers say

The **build is not the constraint**. Parsing 115 MB of JSON takes 0.7 s and
0.27 GB — unremarkable. Even a million tracks loads in 8 s, and that stage
runs once per change.

**The browser is the constraint.** It embeds the whole payload in one HTML
file. At 17 MB (90k tracks) that is sluggish; at 47 MB it is untenable. The
wall is roughly **50,000 tracks**, and it arrives in the general path — which
is exactly what Phase 1.3 is about.

So the trigger is specific and near: the general-mode browser on a large
mixed library.

### Recommendation

**Keep JSON and JSONL as the source of truth. Add SQLite as a derived,
regenerable index — the same status as `views/`.**

Reasons:

- **SQLite is in the standard library.** A database costs nothing against the
  zero-install principle. This is the decisive fact.
- **Inspectability survives.** The manifest stays greppable, diffable text.
  The database is an index, and like the playlists it can be deleted and
  rebuilt.
- **It answers the real question.** A server-backed browser can page and
  filter without shipping the collection to the client — and the panel is
  already a server, so the machinery exists.
- **JSONL is genuinely right for the probe.** Append-only, streamable,
  line-diffable, survives a partial write. Replacing it would be a
  regression.

### What it does *not* solve

Being honest about the parts a database is often assumed to fix:

- it does not make the model better; the facets are the value
- it does not help reconciliation, which is bounded by source quality
- it does not help the scan, which is bounded by ffprobe
- it adds schema migration as a maintenance burden the JSON does not have

### Trigger and plan

Build it when **any** of these is true — not before:

1. a target library exceeds ~50,000 tracks, or
2. the general-mode browser cannot ship its payload to the client, or
3. two processes need concurrent access (panel and CLI writing at once)

When triggered:

```
build  ->  library.json      (source of truth, unchanged)
       ->  library.db        (derived index, gitignored, rebuildable)
```

- one table per tier — track, release, work/session, plus a facet join
- indices on the facets the browser filters: date, composer, work, lineup,
  quality, provenance
- `cratedigger index` builds it; `cratedigger clean` removes it like any
  other artifact
- the browser gains a server-backed mode for large libraries and keeps the
  static single-file mode for small ones, because a self-contained file you
  can email is worth preserving

**Decision for now: do not build it.** The reference archive is 3,398 tracks
and the static browser is 0.64 MB. Adding a database today would be
infrastructure ahead of need, and would dilute the inspectability that is
currently a selling point. Revisit at Phase 1.3, with a real 90k mixed
library in front of us, where the question answers itself.
