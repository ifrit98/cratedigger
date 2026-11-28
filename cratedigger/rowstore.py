"""Per-volume row files that survive a crash: hashes.jsonl, quality.jsonl.

One JSON row per file, keyed on its path on the volume. A pass appends each
row and fsyncs it as soon as the file is done, so a stopped run resumes
where it left off; a row whose size and mtime still match the file is not
redone. At the end the file is rewritten sorted by path, so a resumed run
ends byte-identical to one that was never interrupted.

Beside each file, OUT.index.json records the format version, the volume,
and whether the last run finished ("complete").
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor


def index_path(out):
    return out + ".index.json"


def load_rows(out, vid, version):
    """Rows from an earlier (possibly interrupted) run of this volume."""
    try:
        with open(index_path(out), encoding="utf-8") as fh:
            meta = json.load(fh)
        if meta.get("version") != version or meta.get("volume_id") != vid:
            return {}
    except (OSError, ValueError):
        pass        # a run that died before its index: the rows decide
    rows = {}
    try:
        with open(out, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue            # the half-written last line of a crash
                if r.get("volume_id") != vid or not r.get("path"):
                    return {}
                rows[r["path"]] = r
    except OSError:
        return {}
    return rows


def reusable(row, full, retry_errors=False):
    """True if ROW was made from the file as it is now."""
    if row is None or (row.get("error") and retry_errors):
        return False
    try:
        st = os.stat(full)
    except OSError:
        return False
    return row.get("size") == st.st_size and row.get("mtime") == \
        int(st.st_mtime)


def write_index(out, meta):
    tmp = index_path(out) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    os.replace(tmp, index_path(out))


def compact(out, rows):
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for path in sorted(rows):
            fh.write(json.dumps(rows[path], ensure_ascii=False,
                                sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, out)


def read_by_path(path, keep=None):
    """{path: row} from a JSONL file, or {} when there is none."""
    out = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("path") and (keep is None or keep(r)):
                out[r["path"]] = r
    return out


def fmt_eta(seconds):
    if seconds is None:
        return "?"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return "%dh%02dm" % (h, m) if h else "%dm%02ds" % (m, s)


def _ragged(out):
    """True if OUT ends part-way through a line, as a crash leaves it."""
    try:
        with open(out, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            if not fh.tell():
                return False
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"
    except OSError:
        return False


def run(out, vid, version, rows, todo, fn, workers, stop_env=None,
        start_meta=None):
    """Run FN over TODO (tuples whose first item is the file's full path),
    appending each row to OUT as it finishes. ROWS (from load_rows) gains
    the new rows. Returns how many files were done."""
    total_bytes = 0
    for t in todo:
        try:
            total_bytes += os.path.getsize(t[0])
        except OSError:
            pass
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    # until this run finishes, no earlier run's "complete" stands
    meta = {"version": version, "volume_id": vid, "complete": False}
    meta.update(start_meta or {})
    write_index(out, meta)
    ragged = _ragged(out)
    stop_after = int(os.environ.get(stop_env) or 0) if stop_env else 0
    done = done_bytes = 0
    t0 = last = time.time()
    with open(out, "a", encoding="utf-8") as fh:
        if ragged:
            fh.write("\n")
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for row in pool.map(fn, todo):
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True)
                         + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                rows[row["path"]] = row
                done += 1
                done_bytes += row.get("size") or 0
                if stop_after and done >= stop_after:
                    os._exit(3)          # a test standing in for a crash
                now = time.time()
                if now - last >= 10 or done == len(todo):
                    last = now
                    rate = done_bytes / max(now - t0, 1e-6)
                    eta = ((total_bytes - done_bytes) / rate) if rate else None
                    print("  %d/%d files, %.2f/%.2f GB, about %s left"
                          % (done, len(todo), done_bytes / 1e9,
                             total_bytes / 1e9, fmt_eta(eta)), flush=True)
    return done


def total_size(todo):
    n = 0
    for t in todo:
        try:
            n += os.path.getsize(t[0])
        except OSError:
            pass
    return n
