"""Volume identity: which drive or share a path is on, by an ID that lasts.

    python volumes.py identify PATH       what PATH is on
    python volumes.py where VOLUME_ID     where that volume is mounted now

Read-only. Nothing here writes to any volume. The marker file that names a
network share (`.cratedigger/volume.json` at its root) is only read here;
guard.py writes one (`cratedigger volumes mark`), on a share that is not a
source, backup or scratch volume. Source drives never get a marker.

A volume ID is `vol-<filesystem>-<serial>`, from the filesystem's own serial
number or UUID, never from a drive letter or mount path, which change every
time a drive is plugged in somewhere else. Serials are normalised so one
NTFS, FAT or exFAT drive gets the same ID on Windows and on Linux (Windows
reports the low 32 bits of NTFS's 64-bit serial; so does this). macOS does
not expose those serials, so such a drive gets a different ID on a Mac; the
drives read on a Mac are the Mac-formatted ones (APFS, HFS+).

A network share has no serial of its own (Windows reports one the server
makes up), so a share is identified by its marker only, and refused without
one. When nothing identifies a volume the answer is "unknown", never a guess
built from its path.

Tests set CRATEDIGGER_VOLUME_MAP to a JSON object mapping folders to IDs, so
a fixture folder stands in for a drive. While it is set nothing outside the
map is identified, so a test can never reach a real drive.
"""
import argparse
import json
import ntpath
import os
import plistlib
import re
import subprocess
import sys
import unicodedata

MARKER_DIR = ".cratedigger"
MARKER_FILE = "volume.json"
MAP_ENV = "CRATEDIGGER_VOLUME_MAP"
ROLES = ("source", "primary", "backup", "essentials", "card", "scratch")

# Filesystem names as Windows, macOS and Linux spell them, folded to one.
FS_CANON = {
    "ntfs": "ntfs", "ntfs3": "ntfs", "ntfs-3g": "ntfs",
    "fat": "fat", "fat12": "fat", "fat16": "fat", "fat32": "fat",
    "vfat": "fat", "msdos": "fat",
    "exfat": "exfat",
    "refs": "refs",
    "apfs": "apfs",
    "hfs": "hfs", "hfsplus": "hfs", "hfs+": "hfs",
    "ext2": "ext", "ext3": "ext", "ext4": "ext",
    "xfs": "xfs", "btrfs": "btrfs", "zfs": "zfs",
    "udf": "udf", "iso9660": "iso9660", "cdfs": "iso9660",
    "cd9660": "iso9660",
}
REMOTE_FS = {"cifs", "smb", "smb2", "smb3", "smbfs", "nfs", "nfs4", "afpfs",
             "webdav", "fuse.sshfs"}
# Windows reports these as a 32-bit serial; Linux shows the same number
# (FAT, exFAT) or a 64-bit one whose low half it is (NTFS).
SHORT_SERIAL_FS = {"ntfs", "fat", "exfat"}

MARKER_RE = re.compile(r"^vol-mark-[0-9a-f]{6,64}$")
DF_RE = re.compile(r"^(.*?)\s+\d+\s+\d+\s+\d+\s+\d+%\s+(/.*)$")

DRIVE_REMOTE = 4
SEM_FAILCRITICALERRORS = 0x0001
SEM_NOOPENFILEERRORBOX = 0x8000


# ------------------------------------------------------------ pure parts

def canon_fs(name):
    n = (name or "").strip().lower()
    return FS_CANON.get(n) or re.sub(r"[^a-z0-9]+", "", n) or "unknown"


def canon_serial(fs, raw):
    """The serial in the form Windows prints it, where the two can agree."""
    s = re.sub(r"[^0-9A-Fa-f]", "", str(raw or "")).upper()
    if not s or not s.strip("0"):
        return None
    if fs in SHORT_SERIAL_FS:
        s = s[-8:].rjust(8, "0")
    return s


def make_id(fs, serial):
    return "vol-%s-%s" % (fs, serial)


def finish(info):
    """Turn what the OS reported into an identity, or a reason there is none.

    `info` holds mount, fs, serial, label, capacity_bytes, remote and
    possibly error. The marker, when present, is read and always reported,
    because a backup drive can carry a copy of the NAS's marker: a local
    drive with a serial keeps its own ID and only shows the marker it holds.
    """
    out = {"volume_id": None, "label": info.get("label") or None,
           "serial": info.get("serial"), "fs_type": info.get("fs"),
           "mount": info.get("mount"),
           "capacity_bytes": info.get("capacity_bytes"),
           "remote": bool(info.get("remote")), "marker": None,
           "source": None, "error": info.get("error")}
    if out["mount"]:
        out["marker"], marker_err = read_marker(out["mount"])
    else:
        marker_err = None
    if out["error"] and not out["remote"]:
        return out
    if out["remote"]:
        if out["marker"]:
            out.update(volume_id=out["marker"], source="marker", error=None)
        else:
            out["error"] = marker_err or (
                "a network share has no serial of its own and this one has "
                "no %s/%s marker" % (MARKER_DIR, MARKER_FILE))
    elif out["serial"]:
        out.update(volume_id=make_id(out["fs_type"], out["serial"]),
                   source="serial")
    elif out["marker"]:
        out.update(volume_id=out["marker"], source="marker")
    else:
        out["error"] = marker_err or (
            "no serial number or UUID reported for this %s volume"
            % (out["fs_type"] or "unknown"))
    return out


def read_marker(mount):
    """(marker_id, error). Reads only; a bad marker is an error, not an ID."""
    path = os.path.join(mount, MARKER_DIR, MARKER_FILE)
    if not os.path.isfile(path):
        return None, None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        return None, "unreadable marker %s: %s" % (path, e)
    vid = data.get("volume_id") if isinstance(data, dict) else None
    if not isinstance(vid, str) or not MARKER_RE.match(vid):
        return None, "marker %s has no valid volume_id" % path
    return vid, None


def from_windows(mount, label, serial, fs_name, drive_type, capacity):
    remote = drive_type == DRIVE_REMOTE or mount.startswith("\\\\")
    fs = canon_fs(fs_name)
    ser = None
    if not remote and serial:
        ser = canon_serial(fs, "%08X" % (serial & 0xFFFFFFFF))
    return {"mount": mount, "label": label, "fs": fs, "serial": ser,
            "remote": remote, "capacity_bytes": capacity}


def parse_findmnt(text):
    data = json.loads(text)
    fss = data.get("filesystems") or []
    if not fss:
        raise ValueError("findmnt listed no filesystem")
    f = fss[0]
    return {"mount": f.get("target"), "source": f.get("source") or "",
            "fstype": (f.get("fstype") or "").lower(),
            "uuid": f.get("uuid"), "label": f.get("label")}


def from_linux(fm, fstype=None):
    fs_raw = (fstype or fm["fstype"]).lower()
    remote = fs_raw in REMOTE_FS or fs_raw.startswith("fuse.sshfs")
    fs = canon_fs(fs_raw)
    return {"mount": fm["mount"], "label": fm.get("label"), "fs": fs,
            "serial": None if remote else canon_serial(fs, fm.get("uuid")),
            "remote": remote}


def parse_df(text):
    """(source, mount) from the last line of `df -P PATH`."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    m = DF_RE.match(lines[-1]) if len(lines) >= 2 else None
    if not m:
        raise ValueError("unexpected df output: %r" % text[-200:])
    return m.group(1), m.group(2)


def is_remote_source(source):
    """smbfs (//user@host/share), afp and nfs (host:/path) mounts on a Mac."""
    return (source.startswith("//") or source.startswith("afp_")
            or bool(re.match(r"^[^/\s]+:/", source)))


def from_diskutil(plist_bytes):
    d = plistlib.loads(plist_bytes)
    fs = canon_fs(d.get("FilesystemType"))
    return {"mount": d.get("MountPoint"), "label": d.get("VolumeName"),
            "fs": fs, "serial": canon_serial(fs, d.get("VolumeUUID")),
            "remote": False,
            "capacity_bytes": d.get("TotalSize") or d.get("Size")}


def long_path(path, nt=None):
    """Windows' extended form (\\\\?\\...), so paths over 260 characters work.

    A no-op elsewhere. `nt` forces the Windows behaviour, for tests.
    """
    nt = (os.name == "nt") if nt is None else nt
    if not nt:
        return path
    p = ntpath.abspath(path) if not path.startswith("\\\\?\\") else path
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def short_path(path, nt=None):
    """Undo long_path when the result fits in 260 characters (for ffprobe)."""
    nt = (os.name == "nt") if nt is None else nt
    if not nt:
        return path
    if path.startswith("\\\\?\\UNC\\"):
        p = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        p = path[4:]
    else:
        return path
    return p if len(p) < 260 else path


def relative_to(path, mount):
    """PATH relative to MOUNT with / separators; None when it is outside."""
    rp, rm = os.path.realpath(path), os.path.realpath(mount)
    if os.path.normcase(rp) == os.path.normcase(rm):
        return ""
    try:
        rel = os.path.relpath(rp, rm)
    except ValueError:            # another drive, on Windows
        return None
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return None
    return rel.replace("\\", "/")


def inside(path, mount):
    return relative_to(path, mount) is not None


def leave_out_paths(v):
    """The paths a registered drive's entry leaves out ("leave_out" in
    cratedigger.json): relative to the drive, / separated, NFC, sorted.
    Raises ValueError for one that is empty or climbs out with '..'."""
    out = set()
    for p in v.get("leave_out") or []:
        q = unicodedata.normalize("NFC", str(p)).replace("\\", "/")
        q = q.strip("/")
        if not q or ".." in q.split("/"):
            raise ValueError("%s: leave_out %r is not a path on the drive"
                             % (v.get("alias") or v.get("id"), p))
        out.add(q)
    return sorted(out)


def left_out(path, paths):
    """Whether drive-relative PATH is one of PATHS or below one."""
    if not paths:
        return False
    p = unicodedata.normalize("NFC", path)
    return any(p == q or p.startswith(q + "/") for q in paths)


def _device(path):
    return os.stat(path).st_dev


def spelled_on(path, mount, darwin=None, exists=os.path.exists,
               samefile=os.path.samefile, device=_device):
    """PATH as spelled under MOUNT, or None when it is not on that volume.

    macOS reaches its Data volume through firmlinks: /Users/me/Music is
    /System/Volumes/Data/Users/me/Music, and nothing in the first spelling
    says so. A path that doesn't exist yet is placed by its nearest folder
    that does. /Volumes is reached the same way, so the other spelling of
    a drive mounted there leads into that drive: the device must be the
    mount's too. Elsewhere this is relative_to().
    """
    if relative_to(path, mount) is not None:
        return path
    if not ((sys.platform == "darwin") if darwin is None else darwin):
        return None
    p, tail = os.path.abspath(path), []
    while not exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        tail.insert(0, os.path.basename(p))
        p = parent
    alt = os.path.join(mount, p.lstrip(os.sep))
    try:
        if not (exists(alt) and samefile(alt, p)
                and device(p) == device(mount)):
            return None
    except OSError:
        return None
    return os.path.join(alt, *tail) if tail else alt


def open_volume(root, volume, out):
    """The identity of the volume ROOT is on, for a pass that reads it.

    Exits, saying why, unless ROOT's volume can be identified, is VOLUME
    (when one is given), and OUT -- what the pass writes -- is on another
    volume: a pass never writes to the drive it reads. The result is
    identify()'s, plus `subroot`, ROOT's path on the volume, and `root`,
    ROOT spelled under the mount (they differ on macOS; see spelled_on).
    """
    info = identify(root)
    vid = info.get("volume_id")
    if not vid:
        sys.exit("refusing: cannot identify the volume holding %s: %s"
                 % (root, info.get("error")))
    if volume and vid != volume:
        sys.exit("refusing: %s is on %s, not %s" % (root, vid, volume))
    on = spelled_on(root, info["mount"])
    subroot = relative_to(on, info["mount"]) if on else None
    if subroot is None:
        sys.exit("refusing: %s is not under its mount %s"
                 % (root, info["mount"]))
    if spelled_on(out, info["mount"]) is not None:
        sys.exit("refusing: %s is on the volume being read; cratedigger "
                 "never writes to a drive it reads" % out)
    info["subroot"] = subroot
    info["root"] = on           # ROOT as spelled under the mount
    return info


def multi_volume(manifest):
    """True when a manifest's paths are relative to volumes, not one root."""
    return any((r.get("volume_id") or "legacy") != "legacy"
               for r in manifest.get("releases", []))


def refuse_multi_volume(manifest, what):
    if multi_volume(manifest):
        sys.exit(
            "%s: this manifest was merged from several volumes, and its "
            "paths are relative to each drive, not to one --root.\n"
            "  %s cannot resolve them yet; run it on a single-folder "
            "project." % (what, what))


# ------------------------------------------------------- the test hook

def test_map():
    """[(folder, entry)] from CRATEDIGGER_VOLUME_MAP, or None when unset."""
    raw = os.environ.get(MAP_ENV)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return [("", {"error": "%s is not valid JSON" % MAP_ENV})]
    if not isinstance(data, dict):
        return [("", {"error": "%s must be a JSON object" % MAP_ENV})]
    out = []
    for folder, entry in data.items():
        if isinstance(entry, str):
            entry = {"volume_id": entry}
        out.append((folder, dict(entry)))
    return out


def _norm(p):
    return os.path.normcase(os.path.realpath(p))


def from_map(path, mapping):
    for folder, entry in mapping:
        if entry.get("error"):
            return {"volume_id": None, "mount": None,
                    "error": entry["error"]}
    p = _norm(path)
    best = None
    for folder, entry in mapping:
        f = _norm(folder)
        if p == f or p.startswith(f.rstrip(os.sep) + os.sep):
            if best is None or len(f) > len(_norm(best[0])):
                best = (folder, entry)
    if best is None:
        return {"volume_id": None, "mount": None, "error":
                "not in %s (tests only; nothing else is identified while it "
                "is set)" % MAP_ENV}
    folder, entry = best
    return {"volume_id": entry.get("volume_id"),
            "label": entry.get("label"), "serial": entry.get("serial"),
            "fs_type": entry.get("fs_type", "test"),
            "mount": os.path.abspath(folder),
            "capacity_bytes": entry.get("capacity_bytes"),
            "remote": bool(entry.get("remote")),
            "marker": entry.get("marker"), "source": "test-map",
            "error": None if entry.get("volume_id") else "no volume_id"}


# ---------------------------------------------------- talking to the OS

def _run(cmd, binary=False):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    return p.stdout if binary else p.stdout.decode("utf-8", "replace")


def _capacity(mount):
    try:
        st = os.statvfs(mount)
        return st.f_blocks * st.f_frsize
    except (OSError, AttributeError):
        return None


def _linux(path):
    text = _run(["findmnt", "-J", "-o", "TARGET,SOURCE,FSTYPE,UUID,LABEL",
                 "--target", path])
    if text is None:
        return {"error": "findmnt failed or is not installed"}
    try:
        fm = parse_findmnt(text)
    except ValueError as e:
        return {"error": "findmnt: %s" % e}
    fstype = None
    if fm["fstype"] == "fuseblk" and fm["source"].startswith("/dev/"):
        # ntfs-3g and exfat-fuse both mount as fuseblk; ask the device
        real = _run(["lsblk", "-no", "FSTYPE", fm["source"]])
        if real and real.strip():
            fstype = real.strip().splitlines()[0]
    info = from_linux(fm, fstype)
    info["capacity_bytes"] = _capacity(info["mount"])
    return info


def _macos(path):
    text = _run(["df", "-P", path])
    if text is None:
        return {"error": "df failed for %s" % path}
    try:
        source, mount = parse_df(text)
    except ValueError as e:
        return {"error": str(e)}
    if is_remote_source(source):
        return {"mount": mount, "remote": True, "fs": "smbfs",
                "capacity_bytes": _capacity(mount)}
    data = _run(["diskutil", "info", "-plist", mount], binary=True)
    if data is None:
        return {"mount": mount, "error": "diskutil info failed for %s" % mount}
    try:
        info = from_diskutil(data)
    except Exception as e:  # noqa: BLE001 - plistlib raises several kinds
        return {"mount": mount, "error": "diskutil plist: %s" % e}
    info["mount"] = info.get("mount") or mount
    return info


def _windows(path):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR,
                                       wintypes.DWORD]
    k32.GetVolumePathNameW.restype = wintypes.BOOL
    k32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    k32.GetVolumeInformationW.restype = wintypes.BOOL
    k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    k32.GetDriveTypeW.restype = wintypes.UINT
    k32.GetDiskFreeSpaceExW.argtypes = [
        wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong)]
    k32.GetDiskFreeSpaceExW.restype = wintypes.BOOL
    k32.SetThreadErrorMode.argtypes = [wintypes.DWORD,
                                       ctypes.POINTER(wintypes.DWORD)]
    k32.SetThreadErrorMode.restype = wintypes.BOOL

    # An empty card reader must fail quietly, not pop up "insert a disk".
    old = wintypes.DWORD(0)
    k32.SetThreadErrorMode(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX,
                           ctypes.byref(old))
    try:
        buf = ctypes.create_unicode_buffer(1024)
        if not k32.GetVolumePathNameW(path, buf, len(buf)):
            return {"error": "GetVolumePathNameW failed (error %d)"
                    % ctypes.get_last_error()}
        mount = buf.value
        dtype = k32.GetDriveTypeW(mount)
        label = ctypes.create_unicode_buffer(261)
        fsname = ctypes.create_unicode_buffer(261)
        serial, maxlen, flags = (wintypes.DWORD(0), wintypes.DWORD(0),
                                 wintypes.DWORD(0))
        ok = k32.GetVolumeInformationW(mount, label, 261,
                                       ctypes.byref(serial),
                                       ctypes.byref(maxlen),
                                       ctypes.byref(flags), fsname, 261)
        if not ok and dtype != DRIVE_REMOTE and not mount.startswith("\\\\"):
            return {"mount": mount, "error":
                    "GetVolumeInformationW failed (error %d); the drive may "
                    "be unreadable here (a Mac-formatted drive is read on a "
                    "Mac)" % ctypes.get_last_error()}
        free, total, tfree = (ctypes.c_ulonglong(0), ctypes.c_ulonglong(0),
                              ctypes.c_ulonglong(0))
        cap = None
        if k32.GetDiskFreeSpaceExW(mount, ctypes.byref(free),
                                   ctypes.byref(total), ctypes.byref(tfree)):
            cap = total.value
        return from_windows(mount, label.value, serial.value if ok else 0,
                            fsname.value, dtype, cap)
    finally:
        k32.SetThreadErrorMode(old.value, None)


def identify(path):
    """{volume_id, label, serial, fs_type, mount, capacity_bytes, remote,
    marker, source, error}. volume_id is None, with a reason in error, when
    the volume cannot be identified."""
    path = os.path.abspath(path)
    mapping = test_map()
    if mapping is not None:
        return from_map(path, mapping)
    if not os.path.exists(path):
        return finish({"error": "not found: %s" % path})
    if os.name == "nt":
        info = _windows(path)
    elif sys.platform == "darwin":
        info = _macos(path)
    else:
        info = _linux(path)
    return finish(info)


def candidates():
    """Mount points worth checking for a registered volume."""
    mapping = test_map()
    if mapping is not None:
        return [os.path.abspath(f) for f, e in mapping if f]
    if os.name == "nt":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        return ["%s:\\" % chr(65 + i) for i in range(26) if mask >> i & 1]
    if sys.platform == "darwin":
        try:
            return sorted(os.path.join("/Volumes", n)
                          for n in os.listdir("/Volumes"))
        except OSError:
            return []
    text = _run(["findmnt", "-J", "-l", "-o", "TARGET,SOURCE,FSTYPE"])
    if not text:
        return []
    try:
        fss = json.loads(text).get("filesystems") or []
    except ValueError:
        return []
    return [f["target"] for f in fss
            if (f.get("source") or "").startswith("/dev/")
            or (f.get("fstype") or "").lower() in REMOTE_FS]


def where(volume_id, hints=()):
    """The current mount of VOLUME_ID, or None if it is not connected.

    `hints` (a last-seen mount, a share path) are tried first; a network
    share is not in any drive list and is only found through one.
    """
    seen = set()
    for c in list(hints) + candidates():
        if not c or c in seen:
            continue
        seen.add(c)
        if not os.path.exists(c):
            continue
        info = identify(c)
        if info.get("volume_id") == volume_id:
            return info.get("mount") or c
    return None


def main():
    ap = argparse.ArgumentParser(
        description="Identify volumes by serial or marker (read-only).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("identify", help="what a path is on")
    p.add_argument("path")
    p = sub.add_parser("where", help="where a volume is mounted now")
    p.add_argument("volume_id")
    p.add_argument("--hint", action="append", default=[])
    args = ap.parse_args()
    if args.cmd == "identify":
        info = identify(args.path)
        print(json.dumps(info, indent=1, ensure_ascii=False))
        return 0 if info.get("volume_id") else 1
    if args.cmd == "where":
        mount = where(args.volume_id, args.hint)
        if not mount:
            print("%s is not connected" % args.volume_id)
            return 1
        print(mount)
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
