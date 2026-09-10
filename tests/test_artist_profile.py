"""Adding an artist must be a profile, not a code edit.

Phase 4.0 turned artist mode from a fork into a selection. The guarantees
worth holding onto:

- the **browser core is namespaced per collection**. It used to hardcode
  `coltrane.decisions.v1`, in the shared core, so two artist archives opened
  on one machine wrote their adjudications to the same localStorage key and
  silently overwrote each other.
- **nothing in the shared core names an artist.** A leak there is invisible
  until somebody else's collection is on screen.
- **a profile with a plausible but wrong shape says so.** The profile is the
  entire interface for adding an artist; a `TypeError` from a module-level
  list comprehension tells its author nothing.
- **the payload shape does not drift.** `artist_browser_baseline.txt` covers
  the real archive, which is not in the repo -- this covers the part that can
  travel, by building a manifest in memory and hashing what the browser would
  embed.
"""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, os.pardir, "cratedigger")
sys.path.insert(0, PKG)

import browser_core  # noqa: E402

CASE_COUNT = 14

# A two-track archive, fixed, so the hash below is reproducible anywhere.
MANIFEST = {
    "releases": [{"release_id": "r1", "album": "Sunday at the Vanguard",
                  "is_compilation": False}],
    "tracks": [
        {"track_id": "t1", "release_id": "r1", "path": "1961/01 Alice.flac",
         "recording_date": "1961-06-25", "era": "Trio", "lineup": "Trio",
         "provenance": "live", "authority": "official", "role": "leader",
         "venue": "Village Vanguard", "format_tier": "lossless",
         "album": "Sunday at the Vanguard", "tune": "Alice in Wonderland",
         "duration_seconds": 521, "personnel": ["Bill Evans"],
         "date_source": "folder"},
        {"track_id": "t2", "release_id": "r1", "path": "1961/02 Detour.flac",
         "recording_date": "1961-06-25", "era": "Trio", "lineup": "Trio",
         "provenance": "live", "authority": "official", "role": "leader",
         "venue": "Village Vanguard", "format_tier": "lossless",
         "album": "Sunday at the Vanguard", "tune": "Detour Ahead",
         "duration_seconds": 432, "personnel": ["Bill Evans", "Scott LaFaro"],
         "date_source": "folder"},
    ],
    "counts": {"tracks": 2, "releases": 1, "sessions": 1, "tunes": 2},
}

PAYLOAD_KEYS = ("cols", "tables", "rows")


def payload_hash(data):
    c = {k: data[k] for k in PAYLOAD_KEYS if k in data}
    return hashlib.sha1(json.dumps(c, sort_keys=True,
                                   separators=(",", ":")).encode()
                        ).hexdigest()[:16]


def main():
    fails = []

    def check(label, ok, detail=""):
        status = "ok  " if ok else "FAIL"
        # detail explains a failure; printing it on success is just noise
        print("  [%s] %s%s" % (status, label,
                               "" if ok else ("  -- " + detail if detail
                                              else "")))
        if not ok:
            fails.append(label)

    core = browser_core.APP_HTML

    # ---------------------------------------------------------- namespacing
    check("decision key is derived, not literal",
          "const DEC_KEY = NS + '.decisions.v1'" in core)
    check("namespace comes from the payload", "DATA.ns" in core)
    check("no literal coltrane decision key",
          "'coltrane.decisions.v1'" not in core)
    check("decision export filename is namespaced",
          "NS+'-date-decisions.json'" in core)
    check("decision schema is namespaced", "NS+'-date-decisions/1'" in core)
    check("playlist filename is namespaced", "NS+'-selection.m3u8'" in core)

    # A leak in the *shared* core is the dangerous kind: it only shows up
    # once somebody else's collection is on screen.
    lowered = core.lower()
    check("shared core names no artist",
          "coltrane" not in lowered.replace(
              "// was the literal string 'coltrane', in the *shared* core,"
              " which meant two", ""),
          "found an artist name in browser_core.APP_HTML")

    # ------------------------------------------------------ payload, stable
    sys.argv = ["artist_app"]
    import artist_app  # noqa: E402
    data = artist_app.compact(MANIFEST)
    check("compact produces rows", len(data.get("rows", [])) == 2,
          "got %d" % len(data.get("rows", [])))
    check("payload hash is stable",
          payload_hash(data) == "6aa48c11e5f4a08b",
          "got %s -- legitimate only if the payload shape changed on purpose"
          % payload_hash(data))

    # ------------------------------------------------------------- profiles
    import artist  # noqa: E402
    check("a missing profile is empty, not an error",
          artist._load_profile("__no_such_artist__") == {})

    good = {"eras": [{"from": "1959-01-01", "name": "Trio"}],
            "venues": [{"match": "vanguard", "venue": "Village Vanguard"}],
            "cities": [{"match": "nyc", "city": "New York"}]}
    try:
        artist._check_profile("p.json", good)
        ok = True
    except SystemExit:
        ok = False
    check("a well-formed profile passes", ok)

    for label, bad in (
            ("a list where an object belongs is refused",
             {"eras": [["1959-01-01", "Trio"]]}),
            ("a missing required key is refused",
             {"eras": [{"from": "1959-01-01"}]}),
            ("a malformed venue is refused",
             {"venues": [{"venue": "Village Vanguard"}]})):
        try:
            artist._check_profile("p.json", bad)
            check(label, False, "accepted a malformed profile")
        except SystemExit as e:
            check(label, "worked example" in str(e),
                  "refused, but without pointing at an example")

    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
