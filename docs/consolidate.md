# Consolidating old drives

Several old drives in, one library out. This page grows with each
milestone of the consolidation work. Steps 1 to 8 read the drives and plan
the copy, and write to no drive. Steps 9 to 11 copy to the NAS, prove the
copies, and say when an old drive can be retired. Those write to the NAS
only, from a plan you reviewed, and only with `--execute`. A source drive is
never written.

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
file at its root (`.cratedigger/volume.json`). Write one, then register the
share:

```bash
cratedigger volumes mark \\SERVER\SHARE           # says what it would write
cratedigger volumes mark \\SERVER\SHARE --execute
cratedigger volumes add \\SERVER\SHARE --alias nas --role primary
```

A marker is written only at a share's root, never over an existing one,
and never on a local drive (a drive is identified by its serial) or on a
volume registered as a source, backup or scratch.

The same FAT, exFAT or NTFS drive gets one ID on Windows and on Linux, but a
different one on a Mac, which does not report those serials. Register a
drive on the machine you scan it from.

## 2. List everything on it

```bash
cratedigger census --volume old-laptop
cratedigger census --volume old-laptop --sniff
cratedigger census --volume mac --folder ~/Music     # one folder only
```

One row per file in `output/volumes/<id>/census.jsonl`, with its kind:
audio, sidecar, container, archive, video, image, playlist, os_junk,
app_data or other. app_data is the Music or iTunes app's own library (its
databases and the files in a `.musiclibrary` bundle); it isn't copied.
Archives, disc images and video are listed and never opened.

With `--folder`, only that folder is listed, and `scan` keeps to it. Use it
for music on a computer's own disk, where the drive holds much else.
retire-check then vouches for that folder only, and says so.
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

**Leaving files out.** Personal recordings, or anything else that
shouldn't reach the music share, are left out by drive and path:

```bash
cratedigger volumes leave-out "~/Music/Voice Memos"
cratedigger build
```

That writes `leave_out` on the drive's entry in `cratedigger.json` (paths
relative to the drive) and nothing else. `build` then leaves those files
out of the catalogue before duplicates are found, so no file elsewhere is
marked a duplicate of one that is never copied. `plan` skips them as "left
out by you", and refuses to run if the catalogue was built with a
different `leave_out`, or if a path matches nothing in the census (case
and accents count). The files stay on the drive, and retire-check still
lists them: retiring the drive needs a row for each in
`retire_acceptance.csv`.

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
4. an album folder of its own, before loose tracks in a folder that holds
   other albums;
5. more of the tracks;
6. a rip log or cue sheet;
7. fuller tags;
8. drive preference: `identity.prefer_volumes` in `cratedigger.json`, or
   registration order;
9. path.

The reason is recorded. Another copy's track counts as a duplicate when the
keeper holds the same recording. A track the keeper lacks, such as a bonus
track, is kept from the first copy in that order that has it, and from a
later copy too when its audio differs (FLAC where the first has MP3, say),
so a bonus track is never kept only in the worse quality.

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
[outputs.md](outputs.md). It writes no drive except cratedigger's own
folders, and reads none but those, except for the names of the NAS's
top-level folders, so an artist meets the folder spelling already there. Every file on every source drive gets one row in `files.csv`:

- **copy**: to the NAS, at the path in `copies.csv`;
- **duplicate**: not copied, because its keeper is; it names the keeper and
  where the keeper goes;
- **skipped**, with the reason: archives (extract them and plan again),
  video (it belongs with your video, not the music library), OS files, the
  Music app's library, links, unreadable files, files that aren't an
  album's own, and the pictures and sidecars of a copy that isn't kept
  (unless the same bytes are copied with the keeper).

An album's own files are those in its folder; the pictures, sidecars and
playlists one folder down; and the pictures at any depth in an art folder,
one named like Scans, Artwork, Covers, Booklet or Images. A picture deeper
in any other folder (`Album/Photos/2019/`) stays, so a stray track can't
take a photo collection into the music share; retire-check lists it. A
folder that holds other albums keeps only the pictures, sidecars and
playlists directly in it. Loose tracks at the root the census listed keep only the
files beside them. So they don't take the drive's documents and photos
with them into the music share.

A cluster's keeper is the one you chose in `duplicates_decisions.csv`, or
the preselected one. A cluster with neither is undecided, and every copy in
it is copied. A decision whose cluster has changed since you made it is
listed in `plan.json` and treated as undecided.

**Layout.** Albums go to `{album_artist}/{year} - {album}{edition}/`
(`layout` in `cratedigger.json`), and file names are kept. The album artist
and title are used only when every track's tags agree; the album artist falls
back to the artist when every track has the same one. Otherwise the album
goes to `_Unsorted/<drive alias>/<its folder>/` for you to place, the
folder's path below what the census listed (the drive, or `--folder`). A `/` or
`\` in a tag becomes `_`, so `Live 1/2/03` stays one folder. One artist gets
one folder, however its tags spell the accents or case: the spelling
already at the top of the NAS, else the one with the most accented
letters, then the most albums. Names are changed only where NTFS, exFAT or
SMB can't store them: Unicode normalised to NFC; `\ / : * ? " < > |` and
trailing dots or spaces replaced; Windows' reserved names; paths over 240
characters; and names that differ only in case. Every change is logged in
`copies.csv`.

**The restore record.** The run folder is written to `output/plan/` and to
every record folder, and each copy is read back against its
`SHA256SUMS.txt`. A run folder is never rewritten. Record folders inside the
output folder, or on a source, backup or scratch drive, are refused. The
copier also writes the record to the NAS beside the library, so the NAS's
backup holds it too. It copies nothing unless the record is intact on a
drive other than the NAS.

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

## 9. Copy it

```bash
cratedigger copy --plan 20261128-143000             # a dry run
cratedigger copy --plan 20261128-143000 --execute
```

The dry run checks everything and writes nothing. It shows how many files
are to copy, what is done already, the space, and which drives are
connected. With `--execute` the copier refuses when:

- the run folder doesn't match its `SHA256SUMS.txt`, or isn't executable;
- the catalogue, a census, a probe, the checksums or the decisions it was
  made from have changed (plan again);
- the layout in `cratedigger.json` changed, or a drive it names has another
  role. Registering another drive afterwards, such as the backup, is fine;
- the record isn't intact in a record folder on a drive other than the NAS;
- it doesn't fit.

Then it writes the record to `.cratedigger/records/<run>/` on the NAS and
reads it back, before any music. Each file is read from its source once,
hashed as it is written to `<name>.cdpart`, synced, read back and hashed
again. Both checksums must equal the plan's before the file gets its name,
and nothing is ever overwritten. A different file already at a destination
is refused and left as it is; move it aside yourself, then run the copy
again. Each copied file gets a row in `.cratedigger/ledger.csv` on the NAS.
That ledger is append-only, so where a path has two rows the last one counts.

The copy works one source drive at a time, in path order, so old disks read
sequentially. Stop it at any point, even by pulling a cable, and no file is
left half-written under its real name. Run the same command again: it
removes the `.cdpart` files its plan made (the only files it ever deletes),
skips what is done, and carries on. Each run's log is in `output/logs/`.
One copy to the NAS runs at a time: a second, started from the same output
folder, is refused while the first is running. Don't copy to the NAS from
two machines at once.

## 10. Verify the NAS and its backup

```bash
cratedigger verify --volume nas
cratedigger verify --volume nas-usb             # after the backup has run
cratedigger verify --volume nas --quick         # presence and size only
cratedigger verify --volume nas --sample 5      # re-hash 5%, at random
```

Register the NAS's USB backup as its replica first, with the backup drive
plugged into this machine, so cratedigger identifies it by its own serial:

```bash
cratedigger volumes add F:\ --alias nas-usb --role backup --replica-of nas
```

The backup carries a copy of the NAS's marker, so a backup reached any
other way would have the NAS's ID. That is refused: cratedigger can't tell
two drives with one ID apart.

A full verify re-hashes every file in the ledger. A backup is checked
against the NAS's ledger, or its own copy of it when the NAS isn't
connected. Each file is reported as:

- **ok**;
- **tags changed**: the audio is the same, so the tags were edited. No tag
  run is logged yet, so each one is listed;
- **damaged**: the audio differs or no longer decodes. A lossy file decoded
  by another version of ffmpeg is **changed, can't tell** instead, because
  decoders differ in their last bits;
- **changed**: a file that isn't audio has different bytes;
- **missing**.

Files on the volume that aren't in the ledger, and `.cdpart` files from an
interrupted copy, are listed too. The report is in `output/verify/`.

When files on the NAS are damaged or missing, verify writes a repair plan
(`output/plan/repair-nas-<time>/`, and every record folder). For each file it
names a healthy copy, from the backup or the drive it came from, whichever
still matches the ledger's SHA-256 when the plan is made. Its `files.csv`
lists, for each damaged or changed file, the SHA-256 verify found
(`replaces_sha256`) and where that file will go (`quarantine_path`). Check
it, then copy:

```bash
cratedigger plan --check repair-nas-20261201-090000
cratedigger copy --plan repair-nas-20261201-090000              # dry run
cratedigger copy --plan repair-nas-20261201-090000 --execute
```

The dry run lists the files that will be moved. For each one, the copier
writes and checks the healthy copy first. Then, only if the file in the
library still has the bytes verify found, it moves that file, never deletes
it, to `.cratedigger/quarantine/repair-nas-<time>/` on the NAS, and puts the
copy in its place. Each move is logged in
`.cratedigger/quarantine/repair-nas-<time>.csv`. A file that changed after
verify is left alone; a cover you replaced on purpose, say, shows up as
**changed**, so check the list before you run it. Nothing in quarantine is
removed by cratedigger; delete it yourself once the repair is verified.

A repaired file counts for retire-check only after it is verified again,
on the NAS and on the backup, after the repair.

cratedigger never writes the backup. If it is damaged, repair the NAS first
if needed, then let the NAS's backup job refresh it.

## 11. Retire a drive

```bash
cratedigger retire-check --volume old-laptop
```

The answer is yes only when:

- the drive is connected, and its files are just as the census found them,
  so nothing was added or changed since;
- every file has a checksum (`hash --volume NAME --all`);
- every file is copied, or is a duplicate of a copied keeper, at its
  current checksum. The copy is in the NAS's ledger, and was re-hashed and
  found intact on the NAS and on every registered backup of it, after it was
  copied. A `--quick` verify never counts; a sample counts only for the
  files it drew. The latest result decides, so a copy found damaged since is
  a no;
- every file a plan skipped is accepted in `output/retire_acceptance.csv`.

When the answer is no, the outstanding files are in
`output/retire/<alias>-<time>.csv`. For the skipped ones you are content to
leave behind, fill in `reason`, and save the rows as
`output/retire_acceptance.csv`. Retagged or lossy duplicates (rungs 2 and
3) restore as their keeper, not byte for byte. They are listed in
`output/retire/<alias>-<time>-restores-as-keeper.csv`. retire-check never wipes anything; that is yours to do.
