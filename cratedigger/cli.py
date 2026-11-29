"""cratedigger -- one command for the whole pipeline.

    {PROG} init          point it at a library, once
    {PROG} all           scan, build, views, browser
    {PROG} status        what is configured and what is built

Everything else in this repo is a stage you can still run by hand with
explicit paths. This wraps them so you do not have to repeat
`--root ... --out ... --manifest ...` on every invocation: `init` writes a
small `cratedigger.json` next to your project and every later command reads
it.

Commands
--------
  init      create or update the project config; optionally bootstrap an
            artist profile from MusicBrainz
  status    configuration, artist profile, vocabulary and build state
  volumes   register drives by serial; list them and where they are now
  census    list every file on a registered drive, by kind
  hash      file and audio checksums for a registered drive
  quality   measure whether a drive's lossless files are what they claim
  scan      probe every audio file            (the slow stage)
  build     derive the manifest; merges every scanned drive
  views     generate the playlist splines     (seconds)
  browse    generate the interactive browser and open it
  audit     adversarial data checks
  enrich    pull session data from MusicBrainz / David Wild
  artists   list, show or create artist profiles
  all       scan -> build -> views -> browse
  serve     open a local control panel in your browser
  results   list what was produced and where it is
  clean     remove generated output; never your music or vocab
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

try:
    from . import volumes
except ImportError:      # imported as a top-level module, as the tests do
    import volumes

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_NAME = "cratedigger.json"
VOCAB_DIR = (os.environ.get("CRATEDIGGER_VOCAB")
             or os.path.join(HERE, "vocab"))
ARTISTS_DIR = os.path.join(VOCAB_DIR, "artists")
UA = "cratedigger/1.0 (personal library cataloging)"

AUDIO_EXT = {".flac", ".mp3", ".dsf", ".dff", ".aif", ".aiff", ".aifc",
             ".wav", ".wv", ".ape", ".m4a", ".ogg", ".opus", ".alac"}
SKIP_DIRS = {"System Volume Information", "$RECYCLE.BIN", "_library",
             "_playlists", "Artwork", "artwork", "Scans", "scans", "Logs"}


# ----------------------------------------------------------------- config

def ask(prompt, default=""):
    """Prompt only when there is a human there.

    input() raises EOFError under a script, a pipe or CI, which turned a
    missing flag into a traceback instead of a clear message.
    """
    if not sys.stdin or not sys.stdin.isatty():
        return default
    try:
        return input(prompt).strip().strip('"')
    except (EOFError, KeyboardInterrupt):
        return default


def config_path(start=None):
    return os.path.join(start or os.getcwd(), CONFIG_NAME)


def load_config(required=True):
    p = config_path()
    if not os.path.exists(p):
        # also accept a config sitting beside the toolkit
        alt = config_path(HERE)
        if os.path.exists(alt):
            p = alt
        elif required:
            sys.exit("No cratedigger.json here.\n"
                     f"  Run:  {PROG} init")
        else:
            return {}
    with open(p, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg["_path"] = p
    return cfg


def save_config(cfg, path=None):
    path = path or config_path()
    out = {k: v for k, v in cfg.items() if not k.startswith("_")}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    return path


def out_dir(cfg):
    return os.path.abspath(cfg.get("output") or "output")


def artist_slug(cfg):
    """The profile this project uses. Names its manifest and its browser."""
    return (os.environ.get("CRATEDIGGER_ARTIST")
            or cfg.get("artist") or "coltrane")


def browser_path(cfg):
    name = (artist_slug(cfg) + "-browser.html" if cfg.get("mode") == "artist"
            else "library-browser.html")
    return os.path.join(out_dir(cfg), name)


def manifest_path(cfg):
    name = (artist_slug(cfg) + ".json" if cfg.get("mode") == "artist"
            else "library.json")
    return os.path.join(out_dir(cfg), name)


# ----------------------------------------------------------------- helpers

def prog():
    """How to spell this command back to the user.

    Installed, argv[0] is the console script and the answer is `cratedigger`.
    From a clone it is `python -m cratedigger`. Printing the wrong one sends
    people to a file that no longer exists at the repo root.
    """
    base = os.path.basename(sys.argv[0]).lower()
    if base.startswith("cratedigger") and not base.endswith(".py"):
        return "cratedigger"
    return "python -m cratedigger"


PROG = prog()


def run(script, args, label=None, allow=()):
    if label:
        print(f"\n=== {label} ===", flush=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    # Which artist profile the stage should load. An explicit environment
    # variable wins; otherwise the configured project supplies it. Forwarding
    # only the environment meant `init --artist "Bill Evans"` wrote the slug
    # to the config and no stage ever saw it -- every run silently used the
    # default profile, which is what made artist mode a fork in practice.
    cfg = load_config(required=False)
    artist = (os.environ.get("CRATEDIGGER_ARTIST") or cfg.get("artist"))
    if artist:
        env["CRATEDIGGER_ARTIST"] = artist
    # Several stages have no --out flag and used to guess the output directory
    # as <package>/output-coltrane, which is wrong for every project but the
    # original one. Told rather than guessed.
    if cfg.get("output"):
        env["CRATEDIGGER_OUTPUT"] = out_dir(cfg)
    t0 = time.time()
    proc = subprocess.run([sys.executable, os.path.join(HERE, script)] + args,
                          env=env)
    if proc.returncode != 0 and proc.returncode not in allow:
        sys.exit(f"!! {script} exited {proc.returncode}")
    if label:
        print(f"    [{time.time() - t0:.1f}s]", flush=True)
    return proc.returncode


def survey(root):
    """(files, folders, extensions) without probing anything."""
    n = folders = 0
    exts = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        hit = [f for f in filenames
               if os.path.splitext(f)[1].lower() in AUDIO_EXT]
        if hit:
            folders += 1
            n += len(hit)
            for f in hit:
                e = os.path.splitext(f)[1].lower()
                exts[e] = exts.get(e, 0) + 1
    return n, folders, exts


def mb_get(endpoint, params):
    url = ("https://musicbrainz.org/ws/2/" + endpoint + "?"
           + urllib.parse.urlencode(dict(params, fmt="json")))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    time.sleep(1.1)
    with urllib.request.urlopen(req, timeout=25) as fh:
        return json.loads(fh.read().decode("utf-8"))


# ------------------------------------------------------------------- init

def cmd_init(args):
    cfg = load_config(required=False)
    library = args.library or cfg.get("library")

    if not library:
        print("Point cratedigger at a music folder.\n")
        library = ask("  path to your library: ")
    if not library:
        sys.exit("No library given. Pass one:\n"
                 f'  {PROG} init --library "D:\\Music"')
    library = os.path.abspath(os.path.expanduser(library))
    if not os.path.isdir(library):
        sys.exit(f"not a directory: {library}")

    print(f"\nsurveying {library} ...")
    n, folders, exts = survey(library)
    if not n:
        sys.exit("no audio files found there")
    top = sorted(exts.items(), key=lambda kv: -kv[1])[:5]
    print(f"  {n:,} audio files in {folders:,} folders")
    print("  " + ", ".join(f"{e} {c:,}" for e, c in top))
    print(f"  a full scan will take roughly {n/750:.0f} min")

    mode = args.mode
    if not mode:
        mode = "artist" if args.artist else (
            cfg.get("mode") or ("artist" if folders < 1500 else "library"))
    artist_slug = cfg.get("artist")

    if mode == "artist":
        name = args.artist
        if not name and not artist_slug:
            name = ask("\n  artist for this archive (blank to skip): ")
        if name:
            artist_slug = ensure_profile(name, offline=args.offline)
        elif not artist_slug:
            mode = "library"

    output = args.output or cfg.get("output") or (
        f"output-{artist_slug}" if artist_slug else "output")

    cfg.update({"library": library.replace("\\", "/"),
                "output": output,
                "mode": mode})
    if artist_slug:
        cfg["artist"] = artist_slug
    p = save_config(cfg)

    print(f"\nwrote {p}")
    print(f"  library : {library}")
    print(f"  output  : {output}")
    print(f"  mode    : {mode}"
          + (f" ({artist_slug})" if artist_slug and mode == "artist" else ""))
    print("\nNext:")
    print(f"  {PROG} all        # scan, build, views, browser")
    print(f"  {PROG} status")


def slugify(name):
    s = "".join(c.lower() if c.isalnum() else "-" for c in name)
    return "-".join(x for x in s.split("-") if x)


def ensure_profile(name, offline=False):
    """Find or create vocab/artists/<slug>.json for this artist."""
    os.makedirs(ARTISTS_DIR, exist_ok=True)
    slug = slugify(name)

    # an existing profile wins, matched on slug or on the name inside it
    for fn in sorted(os.listdir(ARTISTS_DIR)):
        if not fn.endswith(".json"):
            continue
        path = os.path.join(ARTISTS_DIR, fn)
        try:
            with open(path, encoding="utf-8") as fh:
                prof = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if fn[:-5] == slug or slugify(prof.get("name", "")) == slug:
            print(f"  using existing profile: {fn[:-5]}  ({prof.get('name')})")
            return fn[:-5]

    print(f"\n  no profile for {name!r} yet -- creating one")
    prof = {
        "_comment": "Artist profile. Everything here is data: copy it, change "
                    "the values, and the same pipeline serves another artist.",
        "slug": slug, "name": name,
        "musicbrainz_mbid": None,
        "active_from": "1900-01-01", "active_to": "2100-01-01",
        "sessions_file": f"{slug}_sessions.json",
        "personnel_file": f"{slug}_personnel.json",
        "eras": [], "venues": [], "cities": [], "other_leaders": [],
    }
    if not offline:
        try:
            res = mb_get("artist", {"query": name, "limit": 3})
            for a in res.get("artists", []):
                if a.get("type") not in ("Person", "Group", "Orchestra"):
                    continue
                prof["musicbrainz_mbid"] = a["id"]
                span = a.get("life-span") or {}
                if span.get("begin"):
                    prof["active_from"] = span["begin"][:10]
                if span.get("ended") and span.get("end"):
                    prof["active_to"] = span["end"][:10]
                    prof["active_to_note"] = (
                        f"{a.get('name')} died {span['end'][:10]}; dates after "
                        "this are release or compilation years, not sessions.")
                prof["name"] = a.get("name") or name
                print(f"  MusicBrainz: {a.get('name')}  "
                      f"[{span.get('begin','?')} - {span.get('end','')}]"
                      f"  {a['id']}")
                break
        except Exception as e:  # noqa: BLE001
            print(f"  (MusicBrainz lookup failed: {type(e).__name__}; "
                  f"profile created with placeholder dates)")

    path = os.path.join(ARTISTS_DIR, slug + ".json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(prof, fh, ensure_ascii=False, indent=1)
    print(f"  wrote vocab/artists/{slug}.json")

    for key, seed in (("sessions_file", {"sessions": []}),
                      ("personnel_file", {"lineups": [], "musicians": []})):
        fp = os.path.join(HERE, "vocab", prof[key])
        if not os.path.exists(fp):
            with open(fp, "w", encoding="utf-8") as fh:
                json.dump(seed, fh, ensure_ascii=False, indent=1)
            print(f"  wrote vocab/{prof[key]}  (empty -- fill as you learn)")

    print("\n  The profile drives dating and personnel. Fill in `eras`,")
    print("  `venues` and `other_leaders` as you go; see")
    print("  vocab/artists/coltrane.json for a worked example.")
    return slug


# ----------------------------------------------------------------- status

def cmd_status(args):
    cfg = load_config(required=False)
    if not cfg:
        print(f"No project here. Run:  {PROG} init")
        return
    lib = cfg.get("library", "")
    out = out_dir(cfg)
    print(f"config   {cfg.get('_path')}")
    if lib or not cfg.get("volumes"):
        print(f"library  {lib}"
              + ("" if os.path.isdir(lib) else "   [MISSING]"))
    for v in cfg.get("volumes", []):
        scanned = os.path.exists(os.path.join(
            volume_dir(cfg, v["id"]), "raw_probe.jsonl"))
        print(f"volume   {v['alias']} ({v['role']}, {v['id']})"
              + ("" if scanned else "   not scanned"))
    print(f"output   {out}")
    print(f"mode     {cfg.get('mode')}"
          + (f"  ({cfg['artist']})"
             if cfg.get("artist") and cfg.get("mode") == "artist" else ""))

    if cfg.get("artist"):
        p = os.path.join(ARTISTS_DIR, cfg["artist"] + ".json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fh:
                prof = json.load(fh)
            print(f"\nartist   {prof.get('name')}")
            print(f"  active {prof.get('active_from')} -> "
                  f"{prof.get('active_to')}")
            print(f"  mbid   {prof.get('musicbrainz_mbid') or '(none)'}")
            print(f"  eras {len(prof.get('eras', []))}, "
                  f"venues {len(prof.get('venues', []))}, "
                  f"leaders {len(prof.get('other_leaders', []))}")
            for key, label in (("sessions_file", "sessions"),
                               ("personnel_file", "personnel")):
                fp = os.path.join(HERE, "vocab", prof.get(key, ""))
                if os.path.exists(fp):
                    with open(fp, encoding="utf-8") as fh:
                        d = json.load(fh)
                    k = "sessions" if label == "sessions" else "lineups"
                    n = len(d.get(k, []))
                    extra = (f", {len(d.get('musicians', []))} musicians"
                             if label == "personnel" else "")
                    print(f"  {label}: {n} {k}{extra}")

    print("\nbuild state")
    raw = os.path.join(out, "raw_probe.jsonl")
    man = manifest_path(cfg)
    for label, path in (("probe", raw), ("manifest", man),
                        ("views", os.path.join(out, "views")),
                        ("browser", browser_path(cfg))):
        if os.path.exists(path):
            if os.path.isdir(path):
                n = sum(len(f) for _r, _d, f in os.walk(path))
                print(f"  {label:9s} {n:,} files")
            else:
                age = (time.time() - os.path.getmtime(path)) / 86400
                print(f"  {label:9s} {os.path.getsize(path)/1024:,.0f} KB"
                      f"   {age:.1f} days old")
        else:
            print(f"  {label:9s} --  not built")

    if os.path.exists(man):
        with open(man, encoding="utf-8") as fh:
            c = json.load(fh).get("counts", {})
        print("\n  " + ", ".join(f"{v:,} {k}" for k, v in c.items()))


# ------------------------------------------------------------------ stages

def library_root(cfg):
    """The single library folder, for the stages that need one."""
    if not cfg.get("library"):
        sys.exit("no library folder configured. This project has only "
                 "registered drives, which\n  `build` merges; views, the "
                 "browser, fingerprints and tags work on one\n  library "
                 f"folder (set one with  {PROG} init).")
    return cfg["library"]


def volume_dir(cfg, vid):
    return os.path.join(out_dir(cfg), "volumes", vid)


def find_volume(cfg, name):
    """The registered volume called NAME (alias or ID), or exit."""
    for v in cfg.get("volumes", []):
        if name in (v.get("alias"), v.get("id")):
            return v
    known = ", ".join(v.get("alias", "?") for v in cfg.get("volumes", []))
    sys.exit(f"no registered volume {name!r}"
             + (f" (registered: {known})" if known else "")
             + f"\n  Register it with:  {PROG} volumes add PATH --alias NAME")


def mounted(v):
    return volumes.where(v["id"], [v.get("last_mount")])


def connected_volume(cfg, name):
    v = find_volume(cfg, name)
    mount = mounted(v)
    if not mount:
        sys.exit(f"{v['alias']} ({v['id']}) is not connected")
    return v, mount


def cmd_volumes(args):
    if args.action == "add":
        return volumes_add(args)
    if args.action == "leave-out":
        return volumes_leave_out(args)
    if args.action == "mark":
        if not args.target:
            sys.exit(f"usage: {PROG} volumes mark SHARE_ROOT [--execute]")
        cfg = load_config(required=False)
        argv = ["mark", args.target]
        if cfg.get("_path"):
            argv += ["--config", cfg["_path"]]
        if args.execute:
            argv.append("--execute")
        run("guard.py", argv)
        return
    cfg = load_config()
    if args.action == "where":
        if not args.target:
            sys.exit(f"usage: {PROG} volumes where ALIAS")
        v, mount = connected_volume(cfg, args.target)
        print(mount)
        return
    vols = cfg.get("volumes", [])
    if not vols:
        print(f"no volumes registered. Add one:  "
              f"{PROG} volumes add PATH --alias NAME")
        return
    for v in vols:
        mount = mounted(v)
        print(f"  {v['alias']:16s} {v['role']:10s} {v['id']:28s} "
              + (mount or "not connected")
              + (f"   replica of {v['replica_of']}"
                 if v.get("replica_of") else ""))
        for p in v.get("leave_out") or []:
            print(f"      leaves out {p}")


def volumes_leave_out(args):
    """Leave a file or folder on a registered source drive out of the
    catalogue, duplicate finding and the plan. Writes cratedigger.json
    only. The files stay on the drive, and retire-check still lists them."""
    if not args.target:
        sys.exit(f"usage: {PROG} volumes leave-out PATH")
    cfg = load_config()
    path = os.path.abspath(os.path.expanduser(args.target))
    if not os.path.exists(path):
        sys.exit(f"not found: {path}")
    info = volumes.identify(path)
    vid = info.get("volume_id")
    v = next((x for x in cfg.get("volumes", []) if x.get("id") == vid),
             None)
    if not vid or not v:
        sys.exit(f"refusing: {path} is not on a registered drive "
                 f"({info.get('error') or vid})")
    if v.get("role") != "source":
        sys.exit(f"refusing: {v['alias']} is a {v.get('role')}, not a "
                 "source; only what is copied from can be left out")
    on = volumes.spelled_on(path, info.get("mount") or "")
    rel = volumes.relative_to(on, info["mount"]) if on else None
    if not rel:
        sys.exit(f"refusing: {path} is not a file or folder on "
                 f"{v['alias']} (the whole drive can't be left out)")
    have = volumes.leave_out_paths(v)
    new = volumes.leave_out_paths({"leave_out": [rel]})[0]
    if new in have:
        print(f"{v['alias']} already leaves out {new}")
        return
    v["leave_out"] = sorted(have + [new])
    p = save_config(cfg, cfg.get("_path"))
    print(f"{v['alias']} now leaves out {new}")
    print(f"  wrote {p}. Next: {PROG} build, then {PROG} plan")


ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def volumes_add(args):
    """Register a volume. Writes cratedigger.json only, never the volume."""
    if not args.target or not args.alias:
        sys.exit(f"usage: {PROG} volumes add PATH --alias NAME "
                 "[--role ROLE]")
    if not ALIAS_RE.match(args.alias):
        sys.exit("an alias is letters, digits, '.', '_' and '-', "
                 "up to 40 characters")
    cfg = load_config(required=False)
    vols = cfg.setdefault("volumes", [])
    if any(v.get("alias") == args.alias for v in vols):
        sys.exit(f"alias {args.alias!r} is already registered")
    if args.role == "backup" and not args.replica_of:
        sys.exit("a backup is registered as the replica of a primary:  "
                 "--replica-of ALIAS")
    if args.replica_of and args.role != "backup":
        sys.exit("--replica-of only applies to --role backup")
    target = None
    if args.replica_of:
        target = next((v for v in vols if v.get("alias") == args.replica_of),
                      None)
        if not target or target.get("role") != "primary":
            sys.exit(f"{args.replica_of!r} is not a registered primary")

    path = os.path.abspath(os.path.expanduser(args.target))
    info = volumes.identify(path)
    vid = info.get("volume_id")
    if not vid:
        hint = ""
        if info.get("remote"):
            hint = ("\n  A network share is identified by a marker file at "
                    "its root. Write one with:\n    "
                    f"{PROG} volumes mark {path}")
        sys.exit(f"cannot register {path}: {info.get('error')}{hint}")
    if target and target.get("id") == vid:
        sys.exit(f"refusing: this backup was identified as {vid}, the ID of "
                 f"{target['alias']!r}, by the marker it carries.\n  Plug "
                 "the backup drive into this machine and register it there, "
                 "so its own serial\n  identifies it: cratedigger can't tell "
                 "apart two drives with one ID.")
    clash = next((v for v in vols if v.get("id") == vid), None)
    if clash:
        sys.exit(f"{vid} is already registered as {clash['alias']!r}")

    entry = {"id": vid, "alias": args.alias, "role": args.role,
             "label": info.get("label"), "fs_type": info.get("fs_type"),
             "serial": info.get("serial"), "identified_by": info.get("source"),
             "last_mount": info.get("mount"),
             "added": time.strftime("%Y-%m-%d")}
    if args.replica_of:
        entry["replica_of"] = args.replica_of
    if info.get("marker") and info.get("source") != "marker":
        entry["marker_seen"] = info["marker"]
    vols.append(entry)
    cfg.setdefault("output", "output")
    cfg.setdefault("mode", "library")
    p = save_config(cfg, cfg.get("_path"))
    print(f"registered {args.alias} as {args.role}: {vid}")
    print(f"  {info.get('label') or '(no label)'}, {info.get('fs_type')}, "
          f"mounted at {info.get('mount')}")
    if os.path.normcase(os.path.realpath(path)) != \
            os.path.normcase(os.path.realpath(info.get("mount") or path)):
        print(f"  (the whole volume is registered; {path} is a folder on it)")
    if entry.get("marker_seen"):
        print(f"  note: it carries a cratedigger marker for "
              f"{entry['marker_seen']}; is it a copy of another volume?")
    print(f"wrote {p}")


def census_root(cfg, v, mount):
    """The folder the drive's census listed: the mount, or with
    `census --folder` that folder, spelled under the mount."""
    path = os.path.join(volume_dir(cfg, v["id"]), "census.summary.json")
    try:
        with open(path, encoding="utf-8") as fh:
            sub = json.load(fh).get("root") or ""
    except (OSError, ValueError):
        sub = ""
    return os.path.join(mount, *sub.split("/")) if sub else mount


def cmd_census(args):
    cfg = load_config()
    v, mount = connected_volume(cfg, args.volume)
    out = os.path.join(volume_dir(cfg, v["id"]), "census.jsonl")
    root = mount
    if args.folder:
        root = os.path.abspath(os.path.expanduser(args.folder))
        print(f"listing only {root}: retire-check will vouch for this "
              "folder, not the whole drive")
    argv = ["--root", root, "--volume", v["id"], "--out", out,
            "--workers", str(args.workers)]
    if args.sniff:
        argv.append("--sniff")
    run("census.py", argv, f"census of {v['alias']}")


def cmd_hash(args):
    cfg = load_config()
    v, mount = connected_volume(cfg, args.volume)
    vdir = volume_dir(cfg, v["id"])
    cen = os.path.join(vdir, "census.jsonl")
    if not os.path.exists(cen):
        sys.exit(f"no census of {v['alias']} yet -- run:  "
                 f"{PROG} census --volume {v['alias']}")
    argv = ["--root", mount, "--volume", v["id"], "--census", cen,
            "--out", os.path.join(vdir, "hashes.jsonl"),
            "--probe", os.path.join(vdir, "raw_probe.jsonl"),
            "--workers", str(args.workers)]
    for flag in ("all", "retry_errors"):
        if getattr(args, flag):
            argv.append("--" + flag.replace("_", "-"))
    run("hashes.py", argv, f"checksums for {v['alias']}")


def cmd_quality(args):
    cfg = load_config()
    v, mount = connected_volume(cfg, args.volume)
    vdir = volume_dir(cfg, v["id"])
    probe = os.path.join(vdir, "raw_probe.jsonl")
    if not os.path.exists(probe):
        sys.exit(f"no scan of {v['alias']} yet -- run:  "
                 f"{PROG} scan --volume {v['alias']}")
    argv = ["--root", mount, "--volume", v["id"], "--probe", probe,
            "--hashes", os.path.join(vdir, "hashes.jsonl"),
            "--out", os.path.join(vdir, "quality.jsonl"),
            "--workers", str(args.workers)]
    for name, value in sorted((cfg.get("quality_thresholds") or {}).items()):
        argv += ["--threshold", f"{name}={value}"]
    if args.retry_errors:
        argv.append("--retry-errors")
    run("quality.py", argv, f"quality of {v['alias']}")


def cmd_scan(args):
    cfg = load_config()
    out = out_dir(cfg)
    # `all` calls this with its own arguments, which have no --volume
    volume = getattr(args, "volume", None)
    from_census = getattr(args, "from_census", False)
    if volume:
        v, mount = connected_volume(cfg, volume)
        vdir = volume_dir(cfg, v["id"])
        os.makedirs(vdir, exist_ok=True)
        root = census_root(cfg, v, mount)
        if getattr(args, "folder", None):
            root = os.path.abspath(os.path.expanduser(args.folder))
        argv = ["--root", root, "--volume", v["id"],
                "--out", os.path.join(vdir, "raw_probe.jsonl"),
                "--workers", str(args.workers or 2)]
        if from_census:
            cen = os.path.join(vdir, "census.jsonl")
            if not os.path.exists(cen):
                sys.exit(f"no census of {v['alias']} yet -- run:  "
                         f"{PROG} census --volume {v['alias']}")
            argv += ["--from-census", cen]
        run("scan.py", argv, f"probing {v['alias']}")
        return
    if from_census:
        sys.exit("--from-census needs --volume")
    if not cfg.get("library"):
        sys.exit(f"no library folder configured; scan a registered drive "
                 f"with  {PROG} scan --volume ALIAS")
    os.makedirs(out, exist_ok=True)
    run("scan.py", ["--root", cfg["library"],
                    "--out", os.path.join(out, "raw_probe.jsonl"),
                    "--workers", str(args.workers or 12)], "probing files")


def cmd_build(args):
    cfg = load_config()
    out = out_dir(cfg)
    raw = os.path.join(out, "raw_probe.jsonl")
    if cfg.get("mode") == "artist":
        if not os.path.exists(raw):
            sys.exit(f"no probe yet -- run:  {PROG} scan")
        run("artist_build.py", ["--raw", raw, "--out", out,
                                  "--root", library_root(cfg)], "deriving model")
        return
    raws, unscanned = [], []
    if cfg.get("library") and os.path.exists(raw):
        raws.append(raw)
    for v in cfg.get("volumes", []):
        if v.get("role") != "source":
            continue
        p = os.path.join(volume_dir(cfg, v["id"]), "raw_probe.jsonl")
        (raws if os.path.exists(p) else unscanned).append(
            p if os.path.exists(p) else v["alias"])
    if not raws:
        sys.exit(f"no probe yet -- run:  {PROG} scan")
    if unscanned:
        print(f"not scanned yet, left out: {', '.join(unscanned)}")
    argv = []
    for r in raws:
        argv += ["--raw", r]
    argv += ["--out", out]
    idc = dict(cfg.get("identity") or {})
    order = [v["id"] for v in cfg.get("volumes", [])]
    by_alias = {v["alias"]: v["id"] for v in cfg.get("volumes", [])}
    if idc.get("prefer_volumes"):
        order = [by_alias.get(x, x) for x in idc["prefer_volumes"]]
    idc["prefer_volumes"] = order
    if cfg.get("quality_thresholds"):
        idc["quality_thresholds"] = cfg["quality_thresholds"]
    argv += ["--identity-config", json.dumps(idc, sort_keys=True)]
    try:
        left = {v["id"]: volumes.leave_out_paths(v)
                for v in cfg.get("volumes", [])
                if v.get("role") == "source" and v.get("leave_out")}
    except ValueError as e:
        sys.exit("refusing: %s" % e)
    argv += ["--leave-out", json.dumps(left, sort_keys=True)]
    if cfg.get("library"):
        argv += ["--root", cfg["library"]]
    run("build.py", argv, "deriving model")


def cmd_views(args):
    cfg = load_config()
    out = out_dir(cfg)
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    if cfg.get("mode") == "artist":
        run("artist_views.py", ["--manifest", man,
                                  "--out", os.path.join(out, "views"),
                                  "--root", library_root(cfg)], "generating views")
    else:
        run("views.py", ["--out", out, "--root", library_root(cfg)],
            "generating views")


def cmd_browse(args):
    cfg = load_config()
    out = out_dir(cfg)
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    if cfg.get("mode") == "artist":
        html = browser_path(cfg)
        run("artist_app.py", ["--manifest", man, "--out", html,
                                "--root", library_root(cfg)], "building browser")
    else:
        html = os.path.join(out, "library-browser.html")
        argv = ["--manifest", man, "--out", html, "--root", library_root(cfg)]
        if cfg.get("title"):
            argv += ["--title", cfg["title"]]
        run("general_app.py", argv, "building browser")
    print(f"\n  {html}")
    if args.open:
        try:
            import webbrowser
            webbrowser.open("file:///" + html.replace("\\", "/"))
            print("  opened in your browser")
        except Exception:  # noqa: BLE001
            print("  (could not open automatically -- open it from disk)")


def cmd_fingerprint(args):
    """Identify tracks by their audio. Optional, and says so when absent."""
    cfg = load_config()
    if args.volume:
        if args.lookup:
            sys.exit("--lookup works on a library folder, not --volume")
        v, mount = connected_volume(cfg, args.volume)
        vdir = volume_dir(cfg, v["id"])
        probe = os.path.join(vdir, "raw_probe.jsonl")
        if not os.path.exists(probe):
            sys.exit(f"no scan of {v['alias']} yet -- run:  "
                     f"{PROG} scan --volume {v['alias']}")
        argv = ["--root", mount, "--volume", v["id"], "--probe", probe,
                "--out", os.path.join(vdir, "fingerprints.jsonl"),
                "--workers", str(args.workers)]
        if args.retry_errors:
            argv.append("--retry-errors")
        run("fingerprint.py", argv, f"fingerprinting {v['alias']}",
            allow=(2,))
        return
    out = out_dir(cfg)
    fp = os.path.join(out, "fingerprints.jsonl")
    argv = ["--root", library_root(cfg), "--out", fp]
    if args.limit:
        argv += ["--limit", str(args.limit)]
    if args.full:
        argv.append("--full")
    if args.lookup:
        argv.append("--lookup")
    if args.key:
        argv += ["--key", args.key]
    # Exit 2 means "fpcalc or an API key is missing", which is a normal
    # state for an optional feature, not a pipeline failure.
    run("fingerprint.py", argv, "fingerprinting", allow=(2,))


def cmd_plan(args):
    """Write the copy plan and its restore record. Changes no drive."""
    cfg = load_config()
    out = out_dir(cfg)
    if args.check:
        folder = args.check if os.path.isdir(args.check) else \
            os.path.join(out, "plan", args.check)
        if not os.path.isdir(folder):
            sys.exit(f"no plan {args.check!r} in {os.path.join(out, 'plan')}")
        run("plan.py", ["--check", folder], f"checking plan {args.check}")
        return
    argv = ["--config", cfg["_path"], "--out", out,
            "--manifest", manifest_path(cfg)]
    if args.to:
        argv += ["--to", args.to]
    if args.run_id:
        argv += ["--run-id", args.run_id]
    run("plan.py", argv, "planning the copy")


def cmd_copy(args):
    """Copy a plan to the NAS. Without --execute, says what it would do."""
    cfg = load_config()
    argv = ["--config", cfg["_path"], "--out", out_dir(cfg),
            "--plan", args.plan]
    if args.execute:
        argv.append("--execute")
    run("copier.py", argv, "copying plan %s" % args.plan
        if args.execute else "copy plan %s (dry run)" % args.plan)


def cmd_verify(args):
    cfg = load_config()
    argv = ["--config", cfg["_path"], "--out", out_dir(cfg),
            "--volume", args.volume]
    if args.quick:
        argv.append("--quick")
    if args.sample is not None:
        argv += ["--sample", str(args.sample)]
    run("verify.py", argv, f"verifying {args.volume}")


def cmd_retire_check(args):
    cfg = load_config()
    sys.exit(run("retire.py", ["--config", cfg["_path"], "--out",
                               out_dir(cfg), "--volume", args.volume],
                 f"can {args.volume} be retired?", allow=(1,)))


def cmd_apply(args):
    cfg = load_config()
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    argv = ["--manifest", man, "--threshold", str(args.threshold)]
    if args.write:
        argv.append("--apply")
    if args.overwrite:
        argv.append("--overwrite")
    if args.tags:
        argv.append("--tags")
    run("apply.py", argv, "scoring findings")


def cmd_duplicates(args):
    cfg = load_config()
    out = out_dir(cfg)
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    html = os.path.join(out, "duplicates.html")
    argv = ["--manifest", man, "--out", html]
    with open(man, encoding="utf-8") as fh:
        merged = "identity" in json.load(fh)
    if not merged:
        argv += ["--root", library_root(cfg)]
    run("duplicates_app.py", argv, "duplicate clusters")
    print(f"\n  {html}")
    if args.open:
        try:
            import webbrowser
            webbrowser.open("file:///" + html.replace("\\", "/"))
            print("  opened in your browser")
        except Exception:  # noqa: BLE001
            print("  (could not open automatically -- open it from disk)")


def cmd_tags(args):
    """The only command that changes your audio files."""
    cfg = load_config()
    out = out_dir(cfg)
    plan = os.path.join(out, "tag_changes.csv")
    if not os.path.exists(plan) and not (args.undo or args.verify):
        sys.exit(f"no tag plan yet -- run:  {PROG} apply --tags")
    argv = ["--plan", plan, "--root", library_root(cfg)]
    for flag in ("write", "yes", "undo", "verify", "force"):
        if getattr(args, flag, False):
            argv.append("--" + flag)
    # exit 2 is "mutagen missing" or "refused a gate", both normal states
    run("tags.py", argv, "tags", allow=(2,))


def cmd_export(args):
    """A copy of the catalogue safe to hand to someone else."""
    cfg = load_config()
    out = out_dir(cfg)
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    dest = args.out or os.path.join(out, "share")
    argv = ["--manifest", man, "--out", dest]
    if cfg.get("mode") == "artist":
        argv.append("--artist")
    title = args.title or cfg.get("title")
    if title:
        argv += ["--title", title]
    run("export.py", argv, "shareable export")


def cmd_audit(args):
    cfg = load_config()
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    run("artist_audit.py", ["--manifest", man, "--root", library_root(cfg)])


def cmd_enrich(args):
    cfg = load_config()
    man = manifest_path(cfg)
    if not os.path.exists(man):
        sys.exit(f"no manifest yet -- run:  {PROG} build")
    src = args.source
    artist_mode = cfg.get("mode") == "artist"
    if src in ("musicbrainz", "all"):
        # The two reconcilers validate differently because the libraries give
        # different signals: an artist archive has titles worth overlapping,
        # a mixed library has durations and little else. See docs/toolkit.md.
        script = "artist_mb.py" if artist_mode else "general_mb.py"
        run(script, ["--manifest", man, "--limit", str(args.limit)],
            "MusicBrainz")
        run(script, ["--manifest", man, "--report"], "MB report")
    if src in ("wild", "all"):
        if not artist_mode or cfg.get("artist") != "coltrane":
            print("\n(skipping Wild: that source covers Coltrane only)")
        else:
            run("coltrane_wild.py", ["--fetch"], "David Wild")
            run("coltrane_wild.py", ["--tracks"], "Wild track proposals")
    if src == "all" and artist_mode and cfg.get("artist") == "coltrane":
        run("artist_consensus.py", [], "three-way consensus")
    print("\nNothing was applied. Review the CSVs in the output directory,")
    print("or adjudicate in the browser's Reconcile mode.")


def cmd_artists(args):
    os.makedirs(ARTISTS_DIR, exist_ok=True)
    if args.create:
        ensure_profile(args.create, offline=args.offline)
        return
    files = sorted(f for f in os.listdir(ARTISTS_DIR) if f.endswith(".json"))
    if not files:
        print("no artist profiles yet")
        print(f"  {PROG} artists --create \"Bill Evans\"")
        return
    print(f"{len(files)} artist profile(s) in vocab/artists/\n")
    for fn in files:
        with open(os.path.join(ARTISTS_DIR, fn), encoding="utf-8") as fh:
            p = json.load(fh)
        print(f"  {fn[:-5]:16s} {p.get('name','?'):26s} "
              f"{p.get('active_from','?')} -> {p.get('active_to','?')}")
        print(f"  {'':16s} eras {len(p.get('eras',[]))}, "
              f"venues {len(p.get('venues',[]))}, "
              f"leaders {len(p.get('other_leaders',[]))}"
              f"{'  [mbid]' if p.get('musicbrainz_mbid') else ''}")


def cmd_serve(args):
    import cratedigger_ui
    cratedigger_ui.serve(port=args.port, open_browser=not args.no_open)



# ---------------------------------------------------------------- results

def _fmt_size(path):
    if os.path.isdir(path):
        n = tot = 0
        for r, _d, files in os.walk(path):
            for f in files:
                n += 1
                try:
                    tot += os.path.getsize(os.path.join(r, f))
                except OSError:
                    pass
        return "%s files, %.1f MB" % (format(n, ","), tot / 1048576)
    return "%s KB" % format(round(os.path.getsize(path) / 1024), ",")


# What each artifact is for. Printed by `results` so the output directory is
# self-explaining rather than a pile of CSVs.
ARTIFACTS = [
    ("raw_probe.jsonl", "every file's tags and audio properties. The "
                        "expensive artifact -- keep it and rebuilds take "
                        "seconds"),
    ("{manifest}", "the manifest: sessions, tunes, releases, tracks"),
    ("chronology.csv", "releases in recording-date order -- the spine, as a "
                       "spreadsheet"),
    ("sessions.csv", "one row per session: date, venue, lineup, tunes"),
    ("tunes.csv", "every tune with version counts, first and last recorded"),
    ("tracks.csv", "every file with all facets. The one to filter in Excel"),
    ("library.csv", "one row per track (general mode)"),
    ("works.csv", "work index with recording counts (general mode)"),
    ("duplicates.csv", "duplicate clusters by confidence and reclaimable "
                       "bytes"),
    ("projection_flat.csv", "proposed flattened tags for simple players. "
                            "Nothing is written to your files"),
    ("mb_conflicts.csv", "where MusicBrainz disagrees with the discography"),
    ("wild_reconciliation.csv", "where David Wild disagrees"),
    ("date_consensus.csv", "three-way verdicts: adopt / contested / "
                           "confirmed / unsourced"),
    ("wild_track_proposals.csv", "per-track session candidates"),
    ("{browser}", "the interactive browser -- open from disk"),
]


def resolve(names, cfg):
    """Substitute the project's own manifest and browser filenames."""
    sub = {"{manifest}": os.path.basename(manifest_path(cfg)),
           "{browser}": os.path.basename(browser_path(cfg))}
    return [sub.get(n, n) for n in names]


def cmd_results(args):
    cfg = load_config()
    out = out_dir(cfg)
    if not os.path.isdir(out):
        sys.exit(f"nothing built yet in %s\n  {PROG} all" % out)
    print("output: %s\n" % out)
    found = 0
    names = resolve([n for n, _w in ARTIFACTS], cfg)
    for name, why in zip(names, [w for _n, w in ARTIFACTS]):
        path = os.path.join(out, name)
        if os.path.exists(path):
            found += 1
            print("  %-28s %18s" % (name, _fmt_size(path)))
            print("  %-28s %s" % ("", why))
    views = os.path.join(out, "views")
    if os.path.isdir(views):
        found += 1
        print("  %-28s %18s" % ("views/", _fmt_size(views)))
        print("  %-28s playlists, one folder per facet:" % "")
        for f in sorted(d for d in os.listdir(views)
                        if os.path.isdir(os.path.join(views, d))):
            n = len([x for x in os.listdir(os.path.join(views, f))
                     if x.endswith(".m3u8")])
            print("  %-30s %-28s %5s" % ("", f, format(n, ",")))
    vroot = os.path.join(out, "volumes")
    names = {v["id"]: v["alias"] for v in cfg.get("volumes", [])}
    for vid in (sorted(os.listdir(vroot)) if os.path.isdir(vroot) else []):
        for f, why in (("census.jsonl", "every file on the drive, by kind"),
                       ("raw_probe.jsonl", "the drive's probe; hours to "
                        "rebuild on an old drive"),
                       ("hashes.jsonl", "file and audio checksums; a full "
                        "read of the drive"),
                       ("quality.jsonl", "measured quality of its lossless "
                        "files"),
                       ("fingerprints.jsonl", "raw fingerprints, for the "
                        "same recording in another format")):
            path = os.path.join(vroot, vid, f)
            if os.path.exists(path):
                found += 1
                print("  %-28s %18s" % ("volumes/%s/%s" % (
                    names.get(vid, vid), f), _fmt_size(path)))
                print("  %-28s %s" % ("", why))
    if not found:
        print("  (empty)")
        return
    bpath = browser_path(cfg)
    browser = bpath if os.path.exists(bpath) else None
    if browser:
        print("\nStart here:  %s" % browser)
        print("  open it from disk -- no server needed")
    print(f"\n  {PROG} clean --dry-run   # what teardown "
          "would remove")


# ------------------------------------------------------------------ clean

def _clean_plan(out, what, cfg=None):
    """(label, path) pairs to remove. Never music, never vocab."""
    groups = {
        "views": [("views", os.path.join(out, "views"))],
        "browser": [("browser", os.path.join(out, n)) for n in
                    resolve(["{browser}"], cfg or {})],
        "reports": [("report", os.path.join(out, n)) for n in (
            "mb_conflicts.csv", "wild_reconciliation.csv",
            "date_consensus.csv", "wild_track_proposals.csv",
            "wild_track_proposals.json")],
        "manifest": [("manifest", os.path.join(out, n)) for n in (
            resolve(["{manifest}"], cfg or {})[0],
            "chronology.csv", "sessions.csv",
            "tunes.csv", "tracks.csv", "library.csv", "works.csv",
            "duplicates.csv", "projection_flat.csv")],
        "probe": [("probe", os.path.join(out, "raw_probe.jsonl"))],
    }
    if what == "outputs":
        want = ["views", "browser", "reports", "manifest"]
    elif what == "all":
        want = list(groups)
    else:
        want = [what]
    plan = []
    for g in want:
        for label, path in groups.get(g, []):
            if os.path.exists(path):
                plan.append((label, path))
    return plan


def _size_of(path):
    if not os.path.isdir(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    tot = 0
    for r, _d, files in os.walk(path):
        for f in files:
            try:
                tot += os.path.getsize(os.path.join(r, f))
            except OSError:
                pass
    return tot


def cmd_clean(args):
    cfg = load_config()
    out = out_dir(cfg)
    plan = _clean_plan(out, args.what, cfg)
    if not plan:
        print("nothing to remove for '%s' in %s" % (args.what, out))
        return

    total = sum(_size_of(p) for _l, p in plan)
    print("would remove from %s:\n" % out)
    for label, path in plan:
        print("  %-9s %s" % (label, os.path.basename(path)))
    print("\n  %d item(s), %.1f MB" % (len(plan), total / 1048576))
    print("\n  Your music is never touched. vocab/ is never touched -- the")
    print("  discography, personnel and cached harvests all survive, and")
    print("  they are the only things a rebuild cannot regenerate.")
    if args.what in ("all", "probe"):
        print("\n  NOTE: removing the probe means the next build needs a")
        print("  full re-scan of your library.")

    if args.dry_run:
        print("\n(dry run -- nothing removed)")
        return
    if not args.yes:
        if ask("\n  type 'yes' to remove: ").lower() != "yes":
            print("  cancelled")
            return

    import shutil
    removed = 0
    for _label, path in plan:
        try:
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
            removed += 1
        except OSError as e:
            print("  !! %s: %s" % (path, e))
    print("\nremoved %d item(s)" % removed)
    print(f"  rebuild with:  {PROG} all")


def cmd_all(args):
    cmd_scan(args)
    cmd_build(args)
    cmd_views(args)
    cmd_browse(args)
    print(f"\nDone. Verify with:  {PROG} audit")


# -------------------------------------------------------------------- main

def build_parser():
    """The whole CLI surface, separated from running it so a
    test can check every subcommand is actually wired up. Five
    of them once set `func=` where the dispatcher reads `fn`,
    and `--help` parsed perfectly for all of them."""
    ap = argparse.ArgumentParser(
        prog=PROG, description=__doc__.replace("{PROG}", PROG),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("init", help="create or update the project config")
    p.add_argument("--library"), p.add_argument("--output")
    p.add_argument("--artist"), p.add_argument("--mode",
                                               choices=["artist", "library"])
    p.add_argument("--offline", action="store_true",
                   help="skip the MusicBrainz lookup")
    p.set_defaults(fn=cmd_init)

    sub.add_parser("status", help="configuration and build state"
                   ).set_defaults(fn=cmd_status)

    p = sub.add_parser("volumes",
                       help="register drives; list them; find one")
    p.add_argument("action", choices=["add", "list", "where", "mark",
                                       "leave-out"])
    p.add_argument("target", nargs="?",
                   help="add: a path on the drive; where: an alias or ID; "
                        "mark: a network share's root; leave-out: a file "
                        "or folder on a source drive to leave out of the "
                        "catalogue and the plan")
    p.add_argument("--alias", help="add: a short name, e.g. old-laptop")
    p.add_argument("--role", choices=volumes.ROLES, default="source")
    p.add_argument("--replica-of", dest="replica_of", metavar="ALIAS",
                   help="add --role backup: the primary it copies")
    p.add_argument("--execute", action="store_true",
                   help="mark: write the marker (otherwise only say what "
                        "would be written)")
    p.set_defaults(fn=cmd_volumes)

    p = sub.add_parser("census", help="list every file on a registered drive")
    p.add_argument("--volume", required=True, metavar="ALIAS")
    p.add_argument("--folder", metavar="PATH",
                   help="list only this folder on the drive")
    p.add_argument("--sniff", action="store_true",
                   help="read 16 bytes of unknown files to find audio")
    p.add_argument("--workers", type=int, default=2)
    p.set_defaults(fn=cmd_census)

    p = sub.add_parser("hash",
                       help="file and audio checksums for a registered drive")
    p.add_argument("--volume", required=True, metavar="ALIAS")
    p.add_argument("--all", action="store_true",
                   help="every file, not only audio (needed to retire it)")
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--workers", type=int, default=2)
    p.set_defaults(fn=cmd_hash)

    p = sub.add_parser("quality", help="measure whether a drive's lossless "
                       "files are what they claim")
    p.add_argument("--volume", required=True, metavar="ALIAS")
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--workers", type=int, default=2)
    p.set_defaults(fn=cmd_quality)

    p = sub.add_parser("scan", help="probe every audio file")
    p.add_argument("--workers", type=int, default=None,
                   help="default 12, or 2 for a registered drive")
    p.add_argument("--volume", metavar="ALIAS",
                   help="scan a registered drive instead of the library")
    p.add_argument("--from-census", action="store_true",
                   help="with --volume: use its census as the file list")
    p.add_argument("--folder", metavar="PATH",
                   help="with --volume: only this folder (default: the "
                        "folder its census listed)")
    p.set_defaults(fn=cmd_scan)

    sub.add_parser("build", help="derive the manifest").set_defaults(
        fn=cmd_build)
    sub.add_parser("views", help="generate playlists").set_defaults(
        fn=cmd_views)

    p = sub.add_parser("browse", help="build the interactive browser")
    p.add_argument("--open", action="store_true", help="open it when done")
    p.set_defaults(fn=cmd_browse)

    p = sub.add_parser("fingerprint",
                       help="identify tracks by audio (needs fpcalc)")
    p.add_argument("--lookup", action="store_true",
                   help="ask AcoustID to identify what was fingerprinted")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--full", action="store_true")
    p.add_argument("--key", default=None,
                   help="AcoustID application key (or set"
                        " CRATEDIGGER_ACOUSTID_KEY)")
    p.add_argument("--volume", default=None, metavar="ALIAS",
                   help="raw fingerprints of a registered drive, for "
                        "duplicate matching (no network)")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--retry-errors", action="store_true")
    p.set_defaults(fn=cmd_fingerprint)

    p = sub.add_parser("apply",
                       help="score findings; write the certain ones")
    p.add_argument("--write", action="store_true",
                   help="actually write into the manifest (default: dry run)")
    p.add_argument("--overwrite", action="store_true",
                   help="also replace values we already have")
    p.add_argument("--tags", action="store_true",
                   help="show the tag writes this would imply (dry run)")
    p.add_argument("--threshold", type=float, default=0.95)
    p.set_defaults(fn=cmd_apply)

    p = sub.add_parser("duplicates",
                       help="review duplicate clusters and emit a script")
    p.add_argument("--open", action="store_true")
    p.set_defaults(fn=cmd_duplicates)

    p = sub.add_parser("plan",
                       help="write the copy plan and restore record "
                            "(changes no drive)")
    p.add_argument("--to", default=None, metavar="ALIAS",
                   help="the primary volume to copy to")
    p.add_argument("--run-id", default=None,
                   help="name the run folder (default: the time)")
    p.add_argument("--check", default=None, metavar="RUN",
                   help="check a written plan before it is executed")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("copy",
                       help="copy a reviewed plan to the NAS, byte for byte "
                            "(dry run without --execute)")
    p.add_argument("--plan", required=True, metavar="RUN")
    p.add_argument("--execute", action="store_true")
    p.set_defaults(fn=cmd_copy)

    p = sub.add_parser("verify",
                       help="re-check a copy volume or its backup against "
                            "the ledger")
    p.add_argument("--volume", required=True, metavar="ALIAS")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--quick", action="store_true",
                   help="presence and size only (never counts as verified)")
    g.add_argument("--sample", type=float, metavar="PERCENT",
                   help="re-hash this share of the files, at random")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("retire-check",
                       help="say whether a source drive can be retired")
    p.add_argument("--volume", required=True, metavar="ALIAS")
    p.set_defaults(fn=cmd_retire_check)

    p = sub.add_parser("tags",
                       help="write tags into your files (opt-in, reversible)")
    p.add_argument("--write", action="store_true")
    p.add_argument("--yes", action="store_true",
                   help="required alongside --write")
    p.add_argument("--undo", action="store_true",
                   help="restore every file to its original tags")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_tags)

    p = sub.add_parser("export",
                       help="a read-only catalogue you can share")
    p.add_argument("--out", default=None, help="directory to write")
    p.add_argument("--title", default=None)
    p.set_defaults(fn=cmd_export)

    sub.add_parser("audit", help="adversarial data checks").set_defaults(
        fn=cmd_audit)

    p = sub.add_parser("enrich", help="pull session data from a source")
    p.add_argument("--source", choices=["musicbrainz", "wild", "all"],
                   default="musicbrainz")
    p.add_argument("--limit", type=int, default=400)
    p.set_defaults(fn=cmd_enrich)

    p = sub.add_parser("artists", help="list or create artist profiles")
    p.add_argument("--create", metavar="NAME")
    p.add_argument("--offline", action="store_true")
    p.set_defaults(fn=cmd_artists)

    sub.add_parser("results", help="list what was produced and where"
                   ).set_defaults(fn=cmd_results)

    p = sub.add_parser("clean", help="remove generated output")
    p.add_argument("what", nargs="?", default="outputs",
                   choices=["views", "browser", "reports", "manifest",
                            "probe", "outputs", "all"],
                   help="'outputs' (default) keeps the probe; "
                        "'all' removes it too")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true", help="skip confirmation")
    p.set_defaults(fn=cmd_clean)

    p = sub.add_parser("serve", help="local control panel in your browser")
    p.add_argument("--port", type=int, default=8420)
    p.add_argument("--no-open", action="store_true")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("all", help="scan, build, views, browser")
    p.add_argument("--workers", type=int, default=12)
    p.add_argument("--open", action="store_true")
    p.set_defaults(fn=cmd_all)

    return ap


def main():
    # Names the console's code page can't show (cp1252 on Windows, when
    # output goes to a pipe) print escaped instead of stopping the command.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    ap = build_parser()
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 0
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
