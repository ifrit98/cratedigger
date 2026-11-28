# Consolidating old drives

Several old drives in, one catalogue out. This page grows with each
milestone of the consolidation work; today it covers the read-only first
half: registering drives, listing everything on them, scanning and merging
their music, and checksumming it. Nothing here writes to any drive.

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

## 5. Merge

```bash
cratedigger build
```

Merges every scanned source drive (and the configured library folder, if
there is one) into one `library.json`. A release is keyed on its drive as
well as its folder, so the same folder name on two drives stays two
releases until duplicate matching says otherwise.

Views, the browser, the duplicates page and tag plans still work on one
library folder only, and refuse a merged manifest rather than resolve its
paths against the wrong drive.
