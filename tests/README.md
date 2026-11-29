# Tests

```bash
python tests/run_tests.py            # everything
python tests/run_tests.py dates      # one suite
```

Stdlib only -- no pytest, no runner to install. The toolkit's zero-install
property applies to its tests.

| suite | covers |
|---|---|
| `test_dates` | date parsing, the lifetime clamp, compilation detection |
| `test_sessions` | discography lookup, personnel precedence, tune normalisation |
| `test_credits` | conductor and ensemble recovery, and its precision guards |
| `test_scan` | incremental scan, on a real library built with ffmpeg |
| `test_artist_profile` | artist mode is a profile, not a fork: the browser core names no artist, decisions are namespaced per collection, malformed profiles say so |
| `test_consolidate` | the messy-drive fixture is as messy as it claims, and what each consolidation milestone must do with it (see below) |

## Checks that run only on Windows

- `test_volumes`: the drive serial read through `ctypes` matches `vol` for
  the temp folder's disk.
- `test_volumes`: a path on another drive letter, where `os.path.relpath`
  raises, is outside a folder, not a crash. It uses a letter no drive has,
  and none Windows remembers as a network mapping, so nothing is reached.
- `test_consolidate`, M4: a restore record written, read back and checked
  through another drive letter. It needs a second letter, made with `subst`
  over a folder on the suite's own disk, and skips without one:

  ```powershell
  mkdir C:\work\second-letter
  subst X: C:\work\second-letter
  $env:CRATEDIGGER_TEST_SECOND_LETTER = "X:"
  python tests\run_tests.py consolidate
  subst X: /d                 # removes the letter; the folder stays
  ```

  It refuses a letter that isn't a `subst` one, or one over another disk,
  because it writes there. CI's Windows jobs make the letter the same way.
  `realpath` resolves a `subst` letter to its folder, so this check doesn't
  reach the other-drive branch above; a real second drive would.

## The messy-drive fixture

`fixtures/messy.py` builds two fake source drives in a temp directory with
ffmpeg, in about two seconds: renamed copies, retagged copies, a lossy
re-encode, a "FLAC" made from a 128k MP3, padded and upsampled hi-res, WMA
and other formats the scan does not see yet, the same path on both drives
holding different music, a truncated file, archives and video, OS junk,
names other filesystems reject, and DSD files (written by
`fixtures/dsf_writer.py`, since ffmpeg cannot encode DSD).

```bash
python tests/fixtures/messy.py /tmp/messy-drives   # build them to look at
```

`test_consolidate` checks two things. The **M0** checks prove the fixture
itself: if the fake FLAC stopped being fake, every later test would pass for
the wrong reason. The **milestone** checks state what the finished tool must
do with the drives; each is tagged M1 to M6 and reported as `PEND` until its
milestone is added to `ENABLED`, so CI stays green while the work lands one
milestone at a time.

One finding the fixture already produced: a truncated FLAC probes as healthy.
Its header still claims the full length, ffprobe reports it, and even a full
decode exits 0 and prints an MD5. The damage shows only as decode errors on
stderr, which is why case 11 is an M2 (checksum) check, not a scan check.

Most cases encode a bug that actually happened, which is why several read
oddly. `26-2` is a Coltrane composition that a track-number stripper reduced
to `2`; the two-letter key `om` matched inside `C-om-plete Copenhagen` and
dated that concert to a Seattle session. The negatives matter more than the
positives -- a wrong answer is worse than a missing one.

## artist_browser_baseline.txt

A hash of the artist browser payload content -- `DATA.rows`, `DATA.tables`
and `DATA.proposals`. The browser core is shared between the artist and
library models, so refactoring it risks silently changing what the artist
archive shows. Regenerate deliberately, never to make a failure go away:

```bash
python - <<'EOF'
import re, json, hashlib
h = open("output-coltrane/coltrane-browser.html", encoding="utf-8").read()
d = json.loads(re.search(r"const DATA = (\{.*?\});
", h, re.S).group(1))
c = {k: d[k] for k in ("cols", "tables", "rows", "proposals", "wild_sessions")
     if k in d}
print(hashlib.sha1(json.dumps(c, sort_keys=True,
                              separators=(",", ":")).encode()).hexdigest()[:16])
EOF
```

It legitimately changes when the manifest changes -- new music, a vocabulary
edit, a parser fix. It must **not** change when only the browser code moves.

**This file is a local check, not a test, and it went stale because of that.**
It still read `ea048a12d6426ba2` from 25 Aug 2026 while the real payload had
moved to `57be0f02909e64ad` -- the phase 2.2 apply run wrote
`musicbrainz_workid` into the manifest on 30 Aug, which is a legitimate
change, and nothing was watching. A procedure nobody runs is not a guarantee.

So the portable half of the guarantee now lives in `test_artist_profile`,
which builds a fixed two-track manifest in memory and hashes what the browser
would embed. That runs in CI on every platform. This file keeps covering what
a synthetic manifest cannot -- the real 3,398-track archive -- and has to be
regenerated by hand when the manifest legitimately moves.
