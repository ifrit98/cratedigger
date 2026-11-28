# Reading the output

What every command prints, what every file is for, and which one to open
first.

```bash
cratedigger results
```

Lists what exists, with sizes and a one-line explanation of each.

## Open this first

```
output-*/coltrane-browser.html
```

One self-contained file, opened from disk. The whole ontology: timeline,
track list, tune index, nine cross-filtering facets, search, `.m3u8` export,
and a Reconcile mode for adjudicating dates. Tracks play in place.

Everything below is the same data in other shapes, for when you want a
spreadsheet or a playlist instead.

## The manifest

| file | |
|---|---|
| `coltrane.json` | the authoritative record: sessions, tunes, releases, tracks, with every facet and its provenance |
| `raw_probe.jsonl` | one line per file, straight from `ffprobe`. **The expensive artifact** — keep it and every rebuild is seconds |
| `library.json` | general mode's manifest, schema `faceted-music-library/2.0`: releases, tracks and works, plus `volumes` (one entry per drive merged) and `files` (each drive's census summary). Releases and tracks carry a `volume_id`; a single library folder is the volume `legacy`, whose IDs are unchanged from 1.0. When the drives have checksums it also has `identity`: recordings held by more than one file, release clusters with their keeper, its reason and each duplicate track, and review clusters (rungs 4 and 5); see [consolidate.md](consolidate.md). `left_out`: the paths `build` left out, by drive (`volumes leave-out`) |
| `identity_conflicts.csv` | a decision sheet: where copies of one release disagree (title, genre, year, folder hints), each value with the copies that hold it. Written only with `identity` |

### Per drive (consolidation)

Under `output/volumes/<volume_id>/`, one folder per registered drive; see
[consolidate.md](consolidate.md).

| file | |
|---|---|
| `census.jsonl` | every file on the drive: path relative to the drive's root, size, mtime, extension, kind, and any read error. OS folders such as `$RECYCLE.BIN` get one row each, marked not walked |
| `census.summary.json` | counts and bytes by kind and extension, unknown extensions, unreadable files, and whether to image the drive first |
| `raw_probe.jsonl` | the drive's probe, paths relative to the drive's root, each record carrying the `volume_id` |
| `hashes.jsonl` | one row per file, sorted by path: `sha256`, and for audio `audio_md5`, `audio_md5_exact`, `ffmpeg`, `decoded_samples`, `flac_check`, `damaged` with its reasons, and decode errors. Field detail is at the top of `cratedigger/hashes.py` |
| `hashes.jsonl.index.json` | when the checksum run finished, the ffmpeg version, and counts |
| `quality.jsonl` | one row per lossless file: each window's band levels and effective bit depth, the flags and the values behind them. Field detail is at the top of `cratedigger/quality.py` |
| `fingerprints.jsonl` | raw Chromaprint fingerprints of the first 120 s of each audio file, for rung 3 of the duplicate ladder (`fingerprint --volume`); format at the top of `cratedigger/identity.py`. Tracks under about 3 s are listed as too short |

Under `output/plan/<run-id>/`, one folder per `cratedigger plan` run: the
restore record. It is also written to every folder under `records` in
`cratedigger.json`, and `clean` never removes it. The sheets are UTF-8 CSV
(with a byte-order mark, so Excel reads accented names) and are written once.

| file | |
|---|---|
| `volumes.csv` | every registered drive: ID, alias, role, label, serial, filesystem, and for sources the census's file count and bytes |
| `files.csv` | every file the census found on every source drive, once: `status` is `copy`, `duplicate` or `skipped`, with the `reason`; its `sha256` and `audio_md5`; for a copy its `dest_path`, for a duplicate its keeper and the keeper's `keeper_dest_path` and `keeper_sha256` |
| `copies.csv` | each file to place on the destination: source drive and path, `dest_path`, `sha256` and size, `placed_by` (which tags placed the album, or why it went to `_Unsorted`), and `renamed` with `rename_reason` for every change to a name |
| `duplicates.csv` | each file not copied because its keeper is: the keeper, its destination, the rung and who confirmed it (`duplicates_decisions.csv`, or preselected) |
| `plan.json` | the inputs and their SHA-256, counts, bytes against the destination's free space, the destination's top-level folders it matched artist spellings against, the paths left out by drive, the record folders, and `executable` with `not_executable_because` |
| `SHA256SUMS.txt` | the SHA-256 of each of the above; `sha256sum -c SHA256SUMS.txt` checks a copy without cratedigger |

A repair plan (`plan/repair-<alias>-<time>/`, written by `verify`) has the
same files. Its `files.csv` lists each missing or damaged file, the copies
tried and which one still matches; for a file still in place, the SHA-256
verify found (`replaces_sha256`) and where it will be moved
(`quarantine_path`). `copies.csv` carries `replaces_sha256` too.

| file | |
|---|---|
| `verify/<volume_id>-<time>.json` | one verify run: its mode (`full`, `sample` or `quick`), the ledger it used, each file's result, and files not in the ledger |
| `retire/<alias>-<time>.csv` | what keeps a drive from being retired, one row per file; fill in `reason` for skipped files you accept |
| `retire/<alias>-<time>-restores-as-keeper.csv` | the drive's retagged or lossy duplicates (rungs 2 and 3): each restores as its keeper, not byte for byte |
| `retire_acceptance.csv` | yours: the skipped files you accept leaving behind (`volume_id`, `path`, `reason`, optionally `sha256`) |
| `logs/copy-<run>-<time>.jsonl` | one copy run, a line per file: copied, replaced, already there, refused or error, with why |

On the NAS, in `.cratedigger/` at its root:

| file | |
|---|---|
| `volume.json` | the marker naming the share (`volumes mark`) |
| `records/<run-id>/` | the restore record of each plan copied to it |
| `ledger.csv` | every file written there: path, size, SHA-256, audio checksum, the run that wrote it, the drive it first came from, and when. Append-only; the last row for a path counts, and a repair adds a row dated when it wrote the file |
| `quarantine/<repair-run>/` | the damaged files a repair moved aside, at their library paths. cratedigger never removes them |
| `quarantine/<repair-run>.csv` | one row per file moved: its path, the SHA-256 it had, where it went, the SHA-256 that replaced it, the copy it came from, when |

Field-by-field detail is in [coltrane.md](coltrane.md) and
[toolkit.md](toolkit.md).

## Spreadsheets

Open in Excel, Numbers, or `pandas`. All UTF-8 with a BOM so Excel gets the
encoding right.

| file | one row per | reach for it when |
|---|---|---|
| `tracks.csv` | audio file | you want to filter on anything — date, era, lineup, venue, provenance, format |
| `chronology.csv` | release, date-ordered | you want the career as a spreadsheet |
| `sessions.csv` | session | you want dates, venues, lineups and what was played |
| `tunes.csv` | tune | you want version counts and first/last recorded |
| `duplicates.csv` | duplicate cluster | you are reclaiming disk (general mode) |
| `projection_flat.csv` | track | you are considering retagging for a simple player |

### Reconciliation reports

| file | |
|---|---|
| `date_consensus.csv` | **start here.** Every release graded `adopt` / `contested` / `single-source` / `confirmed` / `unsourced`. Sort by verdict: `adopt` is where two sources agree and we differ, `contested` is where the sources disagree and a person must rule |
| `mb_conflicts.csv` | where MusicBrainz disagrees, with MBID citations |
| `wild_reconciliation.csv` | where David Wild disagrees, with session numbers |
| `wild_track_proposals.csv` | per-track session candidates and their confidence |

**Nothing in these is applied.** They are decision sheets. Adjudicate in the
browser's Reconcile mode, then:

```bash
python artist_decisions.py --in ~/Downloads/coltrane-date-decisions.json
```

## Playlists

`output-*/views/`, one directory per facet. Plain UTF-8 M3U8 with `#EXTINF`,
so foobar2000, VLC, MusicBee, Kodi and most DAPs read them.

| facet | |
|---|---|
| `by-date/` | one playlist per session date, named to sort chronologically. Plus `_years/` rollups and `_ALL - complete chronology.m3u8` |
| `by-release/` | the album spine, year-prefixed |
| `by-tune/` | every version of a tune, oldest first |
| `by-lineup/`, `by-personnel/` | a band's whole output; everyone who played |
| `by-era/`, `by-venue/`, `by-provenance/`, `by-authority/`, `by-role/`, `by-format/` | the remaining axes |

Load them with **File → Load Playlist**, or drag them in. Multi-select opens
each as its own tab.

> Playlists named `_review ...` are cases the tooling flagged as uncertain —
> an ambiguous conductor, a contested date. They are honest uncertainty, not
> errors.

## What the commands print

**`status`** — config, artist profile with vocabulary sizes, and build state
with file ages. The quickest "where am I".

**`results`** — every artifact, its size, and what it is for.

**`audit`** — findings by severity, with examples:

```
[HIGH]  dates outside the artist's life: 0
[MED ]! junk tune titles: 20  -- unnamed track titles becoming pseudo-tunes
```

`HIGH` is structural and should be zero. `MED` is worth understanding but
usually explainable — the current ones are catalogued in
[coltrane.md](coltrane.md). Exit code is the HIGH count, so it works in a
script.

**`scan`** — a progress line every 250 files, then a count of any that failed
to probe. Failures are normal and categorised: macOS `._*` junk and
WavPack-compressed SACD images are handled, not lost.

**`build`** — counts, then coverage per field, then the facet distributions.
Read the coverage lines per genre, not library-wide: composer and conductor
legitimately do not apply to jazz, so adding jazz dilutes the overall number
while the classical figures are unchanged.

**`enrich`** — what each source returned and how it compares. Never applies
anything.

## In the panel

The right-hand pane streams the same text live, with elapsed time and an exit
status. **What was produced** runs `results` into it. Buttons at the bottom
open the browser or the output folder in your file manager.
