"""The write guard: every write cratedigger makes to a drive goes through here.

CONTRIBUTING rule 1, as code:

- writable(path, vols) says which registered volume PATH is on, and refuses
  unless that volume is a copy volume (primary, essentials or card). Source,
  backup, scratch and unregistered volumes always refuse. A volume ID that
  is registered under any other role as well (a backup carrying the NAS's
  marker, identified by it) refuses too: the guard can't tell which of the
  two drives it is looking at.
- Music and library files may not go inside `.cratedigger/` on a copy
  volume, and cratedigger's own files (the restore record, the ledger, the
  marker) may go only there.
- new_temp() creates `<name>.cdpart` exclusively, and place() moves it to
  its final name without ever replacing a file that is there.
- remove_own_temp() is the only delete: it removes a `.cdpart` file and
  nothing else, and, given the volumes, only where writable() allows.
- check_rel() refuses a relative path from a plan or a ledger that could
  leave its volume: absolute, `..`, empty segments, a drive letter.
- quarantine() moves a damaged file a repair plan replaces into
  `.cratedigger/quarantine/<run>/` on the same volume: a rename, never a
  delete, never over a file already there.

Every path handed to the OS is wrapped in volumes.long_path, so paths over
260 characters work on Windows.

    python guard.py mark PATH [--execute]   write a network share's marker
"""
import argparse
import json
import os
import re
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import volumes  # noqa: E402

COPY_ROLES = ("primary", "essentials", "card")
NEVER_WRITTEN = ("source", "backup", "scratch")
OWN_DIR = volumes.MARKER_DIR           # ".cratedigger"
TEMP_SUFFIX = ".cdpart"


class Refused(Exception):
    """A write the rules don't allow. Nothing was written."""


def check_rel(rel, nt=None):
    """The segments of REL, a path relative to a volume's root; Refused if
    it is absolute, has `.`, `..` or empty segments, or a drive letter."""
    nt = (os.name == "nt") if nt is None else nt
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise Refused("refusing an empty path")
    parts = re.split(r"[/\\]", rel) if nt else rel.split("/")
    bad = (rel.startswith("/") or (nt and rel.startswith("\\"))
           or re.match(r"^[A-Za-z]:", parts[0])
           or any(p in ("", ".", "..") for p in parts)
           or (nt and any(not p.rstrip(" .") for p in parts)))
    if bad:
        raise Refused("refusing %r: a path in a plan or ledger must stay "
                      "inside its volume" % rel)
    return parts


def existing_ancestor(path):
    p = path
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def writable(path, vols, own=False, cache=None):
    """{volume_id, alias, role, mount} for a permitted write to PATH.

    `own` is True for cratedigger's own files, which go in `.cratedigger/`
    at the volume's root; music and library files never do. Raises Refused.
    `cache`, a dict kept by the caller, saves identifying the volume again
    for each file in a folder already seen.
    """
    path = os.path.abspath(path)
    anc = existing_ancestor(path)
    key = os.path.normcase(os.path.realpath(anc))
    if cache is not None and key in cache:
        info = cache[key]
    else:
        info = volumes.identify(anc)
        if cache is not None:
            cache[key] = info
    vid, mount = info.get("volume_id"), info.get("mount")
    if not vid or not mount:
        raise Refused("refusing to write %s: cannot tell which volume it is "
                      "on (%s)" % (path, info.get("error")))
    regs = [v for v in vols if v.get("id") == vid]
    if not regs:
        raise Refused("refusing to write %s: %s is not a registered volume"
                      % (path, vid))
    bad = [v for v in regs if v.get("role") not in COPY_ROLES]
    if bad:
        raise Refused("refusing to write %s: it is on %s, registered as %s "
                      "(%s), which cratedigger never writes"
                      % (path, vid, bad[0].get("alias"), bad[0].get("role")))
    rel = volumes.relative_to(path, mount)
    if rel is None or rel == "":
        raise Refused("refusing to write %s: not inside the volume at %s"
                      % (path, mount))
    first = rel.split("/")[0]
    inside_own = os.path.normcase(first) == os.path.normcase(OWN_DIR)
    if own and not inside_own:
        raise Refused("refusing to write %s: cratedigger's own files go in "
                      "%s/ at the volume's root" % (path, OWN_DIR))
    if not own and inside_own:
        raise Refused("refusing to write %s: %s/ holds cratedigger's own "
                      "files, not music" % (path, OWN_DIR))
    if rel.endswith(TEMP_SUFFIX) and not own:
        raise Refused("refusing to write %s: a %s name is reserved for "
                      "temporary files" % (path, TEMP_SUFFIX))
    return {"volume_id": vid, "alias": regs[0].get("alias"),
            "role": regs[0].get("role"), "mount": mount, "rel": rel}


def makedirs(folder, vols, own=False, cache=None):
    """Create FOLDER (and its parents) on a writable volume."""
    if os.path.isdir(volumes.long_path(folder)):
        return
    writable(os.path.join(folder, "x"), vols, own=own, cache=cache)
    os.makedirs(volumes.long_path(folder), exist_ok=True)


def new_temp(final):
    """Open `<final>.cdpart` for writing; it must not exist."""
    return open(volumes.long_path(final + TEMP_SUFFIX), "xb")


def place(tmp, final):
    """Give the temporary file TMP the name FINAL, never replacing a file.

    Raises FileExistsError when FINAL exists. Windows' rename refuses an
    existing name by itself; elsewhere a hard link does, and a filesystem
    without hard links (exFAT, some shares) gets a check, then a rename.
    """
    t, f = volumes.long_path(tmp), volumes.long_path(final)
    if os.name == "nt":
        os.rename(t, f)
        return
    try:
        os.link(t, f)
    except FileExistsError:
        raise
    except OSError:
        if os.path.lexists(f):
            raise FileExistsError(f)
        os.rename(t, f)
        return
    remove_own_temp(tmp)


def quarantine(final, run_id, vols, cache=None):
    """Move FINAL, a music file on a copy volume, to
    `.cratedigger/quarantine/RUN_ID/<its path>` on the same volume.

    Returns the new path. Both ends pass writable(): FINAL as music, the
    target as cratedigger's own. The target must not exist. Windows' rename
    refuses an existing name by itself; elsewhere it is checked first,
    which is safe because the caller holds the copy lock for the volume.
    """
    info = writable(final, vols, cache=cache)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$", run_id or ""):
        raise Refused("refusing to quarantine under run %r" % run_id)
    target = os.path.join(info["mount"], OWN_DIR, "quarantine", run_id,
                          *info["rel"].split("/"))
    writable(target, vols, own=True, cache=cache)
    makedirs(os.path.dirname(target), vols, own=True, cache=cache)
    f, t = volumes.long_path(final), volumes.long_path(target)
    if not os.path.isfile(f) or os.path.islink(f):
        raise Refused("refusing to quarantine %s: not a regular file"
                      % final)
    if os.path.lexists(t):
        raise Refused("refusing to quarantine %s: %s already exists"
                      % (final, target))
    os.rename(f, t)
    return target


def remove_own_temp(path, vols=None, own=False, cache=None):
    """Delete a temporary file a pass made. Refuses anything else.

    Given the registered volumes, it also refuses unless writable() allows
    the file's final name.
    """
    p = volumes.long_path(path)
    if not path.endswith(TEMP_SUFFIX):
        raise Refused("refusing to delete %s: only %s files are removed"
                      % (path, TEMP_SUFFIX))
    if vols is not None:
        writable(path[:-len(TEMP_SUFFIX)], vols, own=own, cache=cache)
    if os.path.islink(p) or (os.path.exists(p) and not os.path.isfile(p)):
        raise Refused("refusing to delete %s: not a regular file" % path)
    if os.path.exists(p):
        os.remove(p)


def write_new(final, data, vols, own=False):
    """Write bytes DATA to FINAL, which must not exist: temp, then place."""
    writable(final, vols, own=own)
    makedirs(os.path.dirname(final), vols, own=own)
    tmp = final + TEMP_SUFFIX
    remove_own_temp(tmp, vols, own=own)
    with new_temp(final) as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        place(tmp, final)
    except FileExistsError:
        remove_own_temp(tmp, vols, own=own)
        raise


# ----------------------------------------------------------- the marker

def mark(path, vols, execute=False):
    """Write a network share's marker, so it can be registered. 0 or exit.

    The share must be its own root, not already marked, not registered
    under a role cratedigger never writes, and not a drive with a serial
    (that is identified by its serial and needs no marker).
    """
    path = os.path.abspath(os.path.expanduser(path))
    info = volumes.identify(path)
    mount = info.get("mount")
    if not mount:
        sys.exit("refusing: cannot find the volume holding %s (%s)"
                 % (path, info.get("error")))
    if os.path.normcase(os.path.realpath(path)) != \
            os.path.normcase(os.path.realpath(mount)):
        sys.exit("refusing: a marker goes at the share's root, %s, not in "
                 "a folder on it" % mount)
    if not info.get("remote"):
        sys.exit("refusing: %s is a local drive, identified by its serial "
                 "(%s); only a network share needs a marker"
                 % (mount, info.get("volume_id")))
    marker = os.path.join(mount, OWN_DIR, volumes.MARKER_FILE)
    if os.path.lexists(volumes.long_path(marker)):
        sys.exit("refusing: %s exists; a marker is never replaced" % marker)
    vid = info.get("volume_id")
    for v in vols:
        if vid and v.get("id") == vid and v.get("role") in NEVER_WRITTEN:
            sys.exit("refusing: %s is registered as %s (%s)"
                     % (mount, v.get("alias"), v.get("role")))
        if v.get("role") in NEVER_WRITTEN and v.get("last_mount") and \
                os.path.normcase(os.path.realpath(v["last_mount"])) == \
                os.path.normcase(os.path.realpath(mount)):
            sys.exit("refusing: %s was last seen as %s (%s)"
                     % (mount, v.get("alias"), v.get("role")))
    if not execute:
        print("would write %s, naming the share with a new vol-mark- ID.\n"
              "Nothing else on the share is touched. Run again with "
              "--execute to write it." % marker)
        return 0
    new_id = "vol-mark-" + secrets.token_hex(8)
    body = {"volume_id": new_id, "created": time.strftime("%Y-%m-%d"),
            "by": "cratedigger",
            "note": "names this share for cratedigger; do not edit or copy "
                    "it to another share"}
    folder = os.path.dirname(marker)
    os.makedirs(volumes.long_path(folder), exist_ok=True)
    tmp = marker + TEMP_SUFFIX
    remove_own_temp(tmp)
    with new_temp(marker) as fh:
        fh.write((json.dumps(body, indent=1) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    place(tmp, marker)
    got, err = volumes.read_marker(mount)
    if got != new_id:
        sys.exit("wrote %s but it reads back as %s (%s)" % (marker, got, err))
    print("wrote %s: %s\nregister it with:  cratedigger volumes add %s "
          "--alias nas --role primary" % (marker, new_id, mount))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mark", help="write a network share's marker")
    m.add_argument("path")
    m.add_argument("--config", default=None)
    m.add_argument("--execute", action="store_true")
    args = ap.parse_args()
    vols = []
    if args.config and os.path.exists(args.config):
        with open(args.config, encoding="utf-8") as fh:
            vols = json.load(fh).get("volumes") or []
    return mark(args.path, vols, args.execute)


if __name__ == "__main__":
    sys.exit(main())
