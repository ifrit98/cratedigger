# Consolidating old drives

Several old drives in, one catalogue out. This page grows with each
milestone of the consolidation work; today it covers the read-only first
half: registering drives, listing everything on them, scanning and
checksumming their music, measuring its quality, and merging it into one
catalogue with its duplicates found. Nothing here writes to any drive.

## Before you plug a drive in

- **If the operating system offers to initialise, format or repair a drive,
  cancel.** Windows does this for drives it cannot read, such as
  Mac-formatted (HFS+ or APFS) ones. Read those on a Mac instead;
  cratedigger runs there unchanged.
- An old drive that clicks, stalls or throws read errors should be imaged
  first (for example with `ddrescue`) and worked on from the image.
- Keep the output folder on another drive. cratedigger refuses to write its
  output onto a drive it is reading.

## 1. Register the drive

```bash
cratedigger volumes add E:\ --alias old-laptop
```

The drive is identified by its filesystem's serial number or UUID, not its
drive letter, so it is found again when it comes back as `F:` or under
another mount point. Registering writes only `cratedigger.json`; nothing is
written to the drive.

```bash
cratedigger volumes list            # registered drives, and where each is now
cratedigger volumes where old-laptop
```

A network share has no serial of its own, so it is identified by a marker
file at its root (`.cratedigger/volume.json`). cratedigger does not create
markers yet; registering a share waits for that.

The same FAT, exFAT or NTFS drive gets one ID on Windows and on Linux, but a
different one on a Mac, which does not report those serials. Register a
drive on the machine you scan it from.

## 2. List everything on it

```bash
cratedigger census --volume old-laptop
cratedigger census --volume old-laptop --sniff
```

One row per file in `output/volumes/<id>/census.jsonl`, with its kind:
audio, sidecar, container, archive, video, image, playlist, os_junk or
other. Archives, disc images and video are listed and never opened.
`--sniff` reads the first 16 bytes of files whose extension says nothing,
to find audio that has lost its name.

The printed summary gives counts and bytes by kind and extension, unknown
extensions and unreadable files. Check the file count and size against what
the operating system reports for the drive. If more than 0.1% of the drive
could not be read, it says so: image the drive before going further.

## 3. Scan its music

```bash
cratedigger scan --volume old-laptop
cratedigger scan --volume old-laptop --from-census   # reuse the census list
```

Probes every audio file with ffprobe, two at a time by default because old
USB drives stall under parallel reads. Paths are stored relative to the
drive's root, and the scan cache follows the drive rather than its mount
point, so a drive plugged back in under another letter is not probed again.

## 4. Checksum it

```bash
cratedigger hash --volume old-laptop          # audio files
cratedigger hash --volume old-laptop --all    # every file the census found
```

Reads every file once for its SHA-256 and decodes every audio file with
ffmpeg for an audio checksum: the MD5 of the decoded audio, which a retag
does not change. It is the value this command prints, so any one file can
be checked by hand:

```bash
ffmpeg -v error -err_detect crccheck -i FILE -map 0:a:0 -c:a pcm_s32le -f md5 -
```

Lossless checksums are exact and compare across ffmpeg versions. Lossy,
DSD and floating-point checksums compare only between files decoded by the
same ffmpeg version, which each row records. Two machines usually run
different versions.

A file is marked **damaged** only on hard evidence:

- a FLAC whose audio does not match the MD5 stored in its own header, or
  decodes short of the length its header gives;
- a lossless file that decodes with errors, including a failed frame CRC
  (FLAC, WavPack, TTA), or decodes short;
- a DSD file that decodes with errors.

A flipped byte in a FLAC, WavPack or TTA file decodes with no error unless
the CRCs are checked, which is why they are. When cratedigger cannot verify
a FLAC against its header (no MD5 in it, a tag in front of it, a bit depth
other than 16, 24 or 32, more than two channels) it says "not checked"
rather than guessing. Decode errors in a lossy file are recorded but are
never called damage.

Not damaged means no damage was found, not that the file was verified. WAV,
AIFF, ALAC and lossy files carry no checksum of their own, and a truncated
DSF can decode without error, so damage to those can go unseen. A FLAC
whose `flac_check` is `ok` has been verified.

This is a full read of the drive. It resumes where it stopped if
interrupted, and a file whose size and modification time have not changed
is not read again, even with the drive mounted somewhere else. `--all`
checksums every file the census listed, not only the music; it is needed
before a drive can be retired. It does not look inside OS folders such as
`$RECYCLE.BIN`, which the census lists without walking.

Reading a file can update its access time on the drive. To leave even that
untouched, mount the drive read-only.

## 5. Measure its quality

```bash
cratedigger quality --volume old-laptop
```

Checks whether each lossless file is what it claims. It decodes each file
whole if it lasts a minute or less, otherwise three 20-second windows, and
compares the energy in narrow frequency bands. It never measures a file
that hashing found damaged.

- `suspect_lossy_origin`: a FLAC with an encoder's lowpass, made from an
  MP3 or AAC.
- `suspect_upsampled`: a 96 kHz file with nothing above 22 kHz.
- `suspect_padded`: a 24-bit file whose low 8 bits are never used.

Each flag needs a low level and a sharp drop at the cutoff, in every
window. Music that is just dark falls off gradually and isn't flagged.
The thresholds come from synthetic test signals and are **provisional**
until they are calibrated on real recordings. Every measured value is
stored with the flag, so a threshold can be changed (`quality_thresholds`
in `cratedigger.json`) without measuring again. A flag only lowers a copy's
rank where another copy exists. It never removes a file.

## 6. Fingerprint it (optional)

```bash
cratedigger fingerprint --volume old-laptop
```

Stores a raw Chromaprint fingerprint of the first two minutes of every
audio file, so the merge can match one recording across formats: a FLAC and
its MP3. It needs `fpcalc` (`winget install AcoustID.Chromaprint`, `brew
install chromaprint` or `apt install libchromaprint-tools`) and uses no
network. Without it, a lossy copy of an album is left for review and
nothing is preselected. Tracks under about 5 seconds can't be matched this
way; those under 3 seconds are listed as too short. A stopped run resumes
like the checksum pass.

## 7. Merge and find duplicates

```bash
cratedigger build
```

Merges every scanned source drive (and the configured library folder, if
there is one) into one `library.json`. A release is keyed on its drive as
well as its folder, so the same folder name on two drives stays two
releases until duplicate matching says otherwise.

When the drives have checksums, the merge also decides which files are the
same music, strongest evidence first:

| Rung | Test | Confidence |
|---|---|---|
| 1 | same bytes (SHA-256) | certain |
| 2 | same decoded audio | certain |
| 3 | same recording in another format (Chromaprint similarity 0.90 or more, lengths within 2 s) | high, reviewed |
| 4 | same number of tracks, each within 5 s | review only |
| 5 | same album title | review only |

Releases are compared as sets of recordings: same, superset, subset or
overlap. Each cluster gets a keeper, chosen in this order:

1. not damaged, then not flagged by the quality pass;
2. lossless before lossy;
3. higher measured resolution;
4. more of the tracks;
5. a rip log or cue sheet;
6. fuller tags;
7. drive preference: `identity.prefer_volumes` in `cratedigger.json`, or
   registration order;
8. path.

The reason is recorded. Another copy's track counts as a duplicate only if
the keeper holds the same recording. A bonus track that only the other
copy has stays a copy to keep.

Tags and folder hints from every copy are merged into the keeper's entry,
each with its source. A copy filed in a Jazz folder on one drive tells you
about the copy on another. Values that disagree are listed in
`identity_conflicts.csv`, a decision sheet; nothing is resolved
automatically.

```bash
cratedigger duplicates
```

On a merged catalogue the duplicates page shows each cluster's rung, the
quality flags with their measurements, and the keeper's reason. A keeper
is preselected only at rungs 1 and 2, or at rung 3 when the keeper holds
every recording. Nothing is preselected when:

- the best copy is damaged, or the choice came down to another copy being
  damaged;
- the choice came down to a quality flag;
- copies each hold tracks the others lack.

The page changes nothing. Its download, `duplicates_decisions.csv`, goes in
the output folder for the planner. It records which copy of each cluster you
keep (`keep`, `other` or `undecided`), not which tracks are duplicates. The
planner works those out per track for the keeper you chose, so a track only
another copy has is never dropped. Below rung 3, choosing a keeper records a
preference only: no track becomes a duplicate.

Views, the browser and tag plans still work on one library folder only, and
refuse a merged manifest rather than resolve its paths against the wrong
drive.

## 8. Plan the copy

```json
"records": ["D:/cratedigger-records"]
```

First add at least one record folder to `cratedigger.json`, on a drive that
is neither the NAS nor a drive you are consolidating. Then:

```bash
cratedigger plan
cratedigger plan --check 20261128-143000
```

`plan` reads the catalogue, each drive's census and checksums, and
`duplicates_decisions.csv`, and writes the sheets described in
[outputs.md](outputs.md). It reads and writes no drive except cratedigger's
own folders. Every file on every source drive gets one row in `files.csv`:

- **copy**: to the NAS, at the path in `copies.csv`;
- **duplicate**: not copied, because its keeper is; it names the keeper and
  where the keeper goes;
- **skipped**, with the reason: archives (extract them and plan again),
  video (it belongs with your video, not the music library), OS files,
  links, unreadable files, files outside any album folder, and the sidecars
  of a copy that isn't kept.

A cluster's keeper is the one you chose in `duplicates_decisions.csv`, or
the preselected one. A cluster with neither is undecided, and every copy in
it is copied. A decision whose cluster has changed since you made it is
listed in `plan.json` and treated as undecided.

**Layout.** Albums go to `{album_artist}/{year} - {album}{edition}/`
(`layout` in `cratedigger.json`), and file names are kept. The album artist
and title are used only when every track's tags agree; the album artist falls
back to the artist when every track has the same one. Otherwise the album
goes to `_Unsorted/<drive alias>/<its folder>/` for you to place. Names are
changed only where NTFS, exFAT or SMB can't store them: Unicode normalised to
NFC; `\ / : * ? " < > |` and trailing dots or spaces replaced; Windows'
reserved names; paths over 240 characters; and names that differ only in
case. Every change is logged in `copies.csv`.

**The restore record.** The run folder is written to `output/plan/` and to
every record folder, and each copy is read back against its
`SHA256SUMS.txt`. A run folder is never rewritten. Record folders inside the
output folder, or on a source, backup or scratch drive, are refused. The
copier (M6) will also write the record to the NAS beside the library, so the
NAS backup holds it too. It will copy nothing unless the record is intact on
a drive other than the NAS.

A plan is executable only when every file to copy has a checksum (`hash
--volume NAME --all`), the NAS is connected with 5% to spare, and a record
folder is on another drive. Otherwise it is written for review and says why.
A run folder is never edited: the copier checks it against
`SHA256SUMS.txt` and refuses one that changed. To change what is copied,
change the inputs (for duplicates, `duplicates_decisions.csv`) and plan
again.

To restore a drive by hand, take its rows of `files.csv` and copy each file
back from `dest_path` (or `keeper_dest_path` for a duplicate). `sha256`
confirms it for copies and same-bytes duplicates. A rung 2 or 3 duplicate
(a retagged or lossy copy) restores as its keeper.
