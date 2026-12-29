"""Gallery Browser — recursive scan & gallery index (src/scan.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : In-memory + on-disk media index with incremental re-scan.
Requires: Python 3.8+ (standard library only)

Gallery mode needs *every* media file under the root; walking the tree on
every page load would be slow on large libraries, so the scan result is
cached in ``cache/scan.json`` and reused until it's older than ``scan_ttl``
seconds or the root changes.

Since cache format v2 (perf pass P1), the parsed cache and every derived
filter/sort result also live *in memory*, so a ``/api/gallery`` page fetch
that differs only by ``offset`` (infinite scroll, sort click, filter
keystroke) no longer re-reads, re-parses, re-filters or re-sorts the
multi-MB on-disk cache — it is a sub-millisecond slice:

* the parsed scan is held in ``_mem``; the on-disk file is (re)read only
  when the in-memory copy is absent, stale for this root, or the file's
  mtime changed by an external writer — our own debounced writes are
  recognised through ``_own_write_mtime`` (M2) — the file remains a restart
  optimization;
* the filtered+sorted list is cached per (entries, filter, kind, sort,
  direction), the only thing that changes between page fetches is the
  ``offset`` slice — the cache is LRU-bounded (perf M1): at the cap the
  single oldest key is evicted instead of dropping the whole cache, so a
  burst of distinct filter keystrokes no longer throws away the hot
  unfiltered result;
* ``name_l`` (``name.lower()``) is precomputed once at scan time so
  filter/sort never call ``.lower()`` again;
* the disk write (``json.dump`` of the whole cache) runs in a background
  thread, debounced, with compact separators (perf M6) — it never sits in
  the request path;
* stale-while-revalidate: once the TTL expires, requests are answered from
  the stale cache immediately while a single background thread re-scans,
  so the periodic refresh is invisible.

Since cache format v3 (perf review H3), the cache additionally stores the
per-directory maps (``dirs``: dir → mtime, ``direct``: dir → the media
entries directly inside it), so the periodic re-scan is *incremental*:
every directory is stat'ed (O(dirs), not O(files)), but the file listing
(scandir + per-file stat) is repeated only for directories whose own or
an ancestor's mtime changed — usually ~zero work, instead of a full
re-walk of the whole tree every ``scan_ttl`` while the Gallery is open.
(A renamed directory keeps its mtime but arrives under a new path, so its
previous-walk lookup misses and it is re-walked; a deleted directory's
whole subtree is dropped from the index.)

``prescan()`` (perf M3) starts the first scan in the background at server
startup, so the first ``/api/gallery`` request usually finds a ready scan
instead of paying for a full tree walk in the request thread.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import OrderedDict

from .config import (
    MAX_SCAN_ENTRIES,
    SCAN_CACHE_PATH,
    ensure_cache_dirs,
    get_config,
    classify_kind,
)
from .ctime import creation_time
from .durations import (cancel_warm, ensure_durations, full_path, get_many,
                        start_warm)
from .log import log_error
from .thumbnails import cancel_thumb_warm, start_thumb_warm, sweep_thumb_cache


# ---------------------------------------------------------------------------
# 1. Global constants & in-memory scan state (perf pass P1)
# ---------------------------------------------------------------------------

CACHE_VERSION: int = 3   # v3 stores the per-dir maps used by the incremental
                         # rescan (v1/v2 caches are rejected → one-time rescan)
_SORT_CACHE_MAX: int = 64  # distinct (filter,kind,sort,dir) results to keep

# M2: bound on how many videos ONE gallery request may probe synchronously
# (sort=duration).  Probing runs on the shared probe pool under GENERATE_SEM,
# but the request thread still waits for it — on a cold library (the
# background warmer has not filled durations.db yet) probing every video here
# would block the request for minutes.  DB hits are always resolved; only the
# probing is capped, and unprobed videos sort as unknown (-1).  The warmer
# and the client's POST /api/durations keep filling the DB either way, so
# later requests see more resolved lengths.
_DUR_REQUEST_PROBE_MAX: int = 100

_mem = None      # {"root","t","entries","direct","dirs","mtime","_gen"}
_mem_lock: threading.Lock = threading.Lock()
_gen: int = 0    # bumped on every _mem swap; lets a background disk write
                 # tell "the state I was writing" from "a newer state"

# (scan generation, filter_lower, kind, sort, direction) -> filtered+sorted
# list. The generation is unique per installed scan (bumped on every _mem
# swap, never reused), so a re-scan can never serve a list derived from an
# older scan; the cache is also cleared on every swap as a second guard.
# OrderedDict so hits can move the key to the end and the eviction below
# is a true LRU (perf M1).
_sort_cache: "OrderedDict" = OrderedDict()
# H2 fix: get_gallery() runs in ThreadingHTTPServer handler threads and
# OrderedDict is not thread-safe — concurrent move_to_end()/popitem()/
# __setitem__() from several handlers could corrupt its internal linked
# list. Every access to _sort_cache is therefore guarded by the lock below.
_sort_cache_lock: threading.Lock = threading.Lock()


def _clear_sort_cache() -> None:
    """Drop the whole filter/sort cache (root change / new scan state)."""
    with _sort_cache_lock:
        _sort_cache.clear()

_rescan_lock: threading.Lock = threading.Lock()
_rescan_in_flight: bool = False

_write_lock: threading.Lock = threading.Lock()
_write_queued: bool = False

# M2: mtime of the most recent scan.json write performed by THIS process.
# _load_entries() uses it to tell "our own debounced writer moved the file"
# apart from "something external rewrote it" — without it, every server-side
# write made the next request re-parse the whole multi-MB cache file.
_own_write_mtime: float | None = None


# ---------------------------------------------------------------------------
# 2. Tree walking (full + incremental)
# ---------------------------------------------------------------------------

def _scan_dir_listing(dir_path: str, root: str) -> tuple:
    """List ONE directory: (media entries directly inside it, sub-dirs).

    The sub-dir list carries each child's mtime (from the dirent's own
    stat — no extra syscall).  Used by both the full walk and the
    incremental re-scan."""
    entries: list = []
    subdirs: list = []
    try:
        dir_items = os.scandir(dir_path)
    except OSError:
        return entries, subdirs
    with dir_items:
        for dirent in dir_items:
            try:
                if dirent.is_junction():
                    # H2: reparse points are not real subtrees — a junction
                    # pointing at an ancestor re-enters the walk forever,
                    # and junctions are ubiquitous in Windows user profiles
                    # (their contents would otherwise be indexed twice).
                    # Dir symlinks need no check here: with
                    # follow_symlinks=False they are neither dirs nor
                    # files, so the branches below already skip them.
                    continue
                if dirent.is_dir(follow_symlinks=False):
                    dir_stats = dirent.stat(follow_symlinks=False)
                    subdirs.append((dirent.path, int(dir_stats.st_mtime_ns)))
                elif dirent.is_file(follow_symlinks=False):
                    kind = classify_kind(dirent.name)
                    if kind not in ("image", "video"):
                        continue
                    file_stats = dirent.stat(follow_symlinks=False)
                    rel_path = os.path.relpath(dirent.path, root).replace(os.sep, "/")
                    name = dirent.name
                    entries.append({
                        "name": name,
                        "name_l": name.lower(),
                        "rel": rel_path,
                        "kind": kind,
                        "size": file_stats.st_size,
                        "mtime": int(file_stats.st_mtime),
                        "ctime": creation_time(dirent.path, file_stats),
                    })
            except OSError:
                continue        # vanished/unreadable entry — keep scanning
    return entries, subdirs


def _walk_full(root: str, max_entries: int = MAX_SCAN_ENTRIES) -> tuple:
    """Full tree walk: (sorted flat entries, direct, dirs).

    `direct` maps an absolute dir path to the media entries directly
    inside it; `dirs` maps an absolute dir path to its mtime (ns).  The
    flat list is the same one the pre-v3 cache held, re-derived here by
    concatenation so the per-dir maps are the single source of truth.
    """
    direct: dict = {}
    dirs: dict = {}
    try:
        root_mtime = int(os.stat(root).st_mtime_ns)
    except OSError:
        return [], {}, {}
    dirs[root] = root_mtime
    stack = [root]
    total = 0
    while stack and total < max_entries:
        dir_path = stack.pop()
        dir_entries, subdirs = _scan_dir_listing(dir_path, root)
        direct[dir_path] = dir_entries
        total += len(dir_entries)
        for sub_path, sub_mtime in subdirs:
            dirs[sub_path] = sub_mtime
            stack.append(sub_path)
    flat = [entry for dir_entries in direct.values() for entry in dir_entries]
    flat.sort(key=lambda entry: entry["name_l"])
    return flat, direct, dirs


def _refresh_media_stats(dir_path: str, entries: list) -> list:
    """Refresh the stamps of one directory's media entries (review M1).

    A directory's mtime only moves when its *entries* change (add/remove/
    rename) — overwriting a file's content, or touching it, leaves the
    directory's mtime untouched.  The incremental rescan therefore skips
    such a directory entirely, and a file edited in place would keep the
    stale size/mtime from the previous walk (thumbnails and durations
    self-heal — they are keyed by the file's own mtime — but the index
    metadata, and the size/ctime sorts built on it, would not).  This
    re-stats the directory's media files — one os.stat per file, no scandir,
    no relpath — replacing entries whose stamp changed and dropping ones
    that vanished (the same treatment the re-walk gives them).

    Runs only on the background rescan thread, so the extra syscalls never
    sit in a request.  The previous state's lists are never mutated in
    place: a changed or dropped entry produces a fresh list (changed files
    get fresh entry dicts), preserving the consistency invariant
    _schedule_disk_write() relies on; when nothing changed the original
    list object is returned as-is.  Residual limitation: an edit landing
    between two rescans is picked up by the next one (<= scan_ttl) — the
    same latency every other change has."""
    result: list = []
    changed = False                     # nothing changed -> return `entries` itself
    for entry in entries:
        full_path = os.path.join(dir_path, entry["name"])
        try:
            file_stats = os.stat(full_path)
        except OSError:
            changed = True              # vanished/inaccessible — the fresh
            continue                    # list simply omits it
        if (file_stats.st_size == entry["size"]
                and int(file_stats.st_mtime) == entry["mtime"]):
            result.append(entry)        # untouched — reuse the old entry object
            continue
        changed = True
        result.append(dict(entry,
                           size=file_stats.st_size,
                           mtime=int(file_stats.st_mtime),
                           # ctime follows creation_time() so the entry stays
                           # correct if birth-time detection is ever restored
                           ctime=creation_time(full_path, file_stats)))
    return result if changed else entries


def _rescan_incremental(root: str, prev_direct: dict, prev_dirs: dict,
                        max_entries: int = MAX_SCAN_ENTRIES) -> tuple:
    """Re-walk only what changed since the previous walk (perf H3).

    Every directory is stat'ed (O(dirs), not O(files)), but the file
    listing (scandir + per-file stat) is repeated only for directories
    whose own mtime changed or that are new to the tree (a rename keeps
    the mtime but not the path, so the previous-walk lookup misses).
    Directories whose mtime (and ancestor chain) is unchanged keep their
    old entry lists untouched; a directory that vanished has its whole
    subtree dropped.  Returns (flat, direct, dirs) like _walk_full().

    A directory mtime cannot reveal in-place file edits (review M1), so
    unchanged directories get their media entries' stamps refreshed with a
    per-file stat pass instead (_refresh_media_stats) — background-thread
    work, never in a request."""
    direct = dict(prev_direct)
    dirs = dict(prev_dirs)
    # previous walk's tree, indexed parent dir → [child dirs]
    children_of: dict = {}
    for dir_path in prev_direct:
        children_of.setdefault(os.path.dirname(dir_path), []).append(dir_path)

    def drop_subtree(dir_path: str) -> None:
        direct.pop(dir_path, None)
        dirs.pop(dir_path, None)
        for child in children_of.pop(dir_path, []):
            drop_subtree(child)

    try:
        root_mtime = int(os.stat(root).st_mtime_ns)
    except OSError:
        return [], {}, {}
    dirs[root] = root_mtime
    stack = [root]
    while stack:
        dir_path = stack.pop()
        try:
            mtime = int(os.stat(dir_path).st_mtime_ns)
        except OSError:
            drop_subtree(dir_path)      # gone: its entries leave the index
            continue
        if mtime == prev_dirs.get(dir_path):
            # unchanged since the previous walk — the entries directly
            # inside (and below, once each child is checked) are still
            # valid; still check every child, since a child's own mtime
            # can change without the parent's
            dirs[dir_path] = mtime
            # M1: the directory mtime cannot reveal in-place file edits —
            # refresh the stamps of this directory's media entries with a
            # per-file stat pass (background thread only)
            direct[dir_path] = _refresh_media_stats(
                dir_path, direct.get(dir_path, []))
            stack.extend(children_of.get(dir_path, []))
            continue
        dirs[dir_path] = mtime
        dir_entries, subdirs = _scan_dir_listing(dir_path, root)
        direct[dir_path] = dir_entries
        sub_now = {sub_path for sub_path, _mtime in subdirs}
        for child in children_of.get(dir_path, []):
            if child not in sub_now:     # deleted/renamed away
                drop_subtree(child)
        for sub_path, _sub_mtime in subdirs:
            stack.append(sub_path)       # the child's own stat decides it
    flat = [entry for dir_entries in direct.values() for entry in dir_entries]
    flat.sort(key=lambda entry: entry["name_l"])
    if len(flat) > max_entries:
        # honour the entry cap like the full walk: drop the name-sorted
        # overflow from the per-dir lists too, so the next incremental
        # starts from a consistent state
        dropped = {id(entry) for entry in flat[max_entries:]}
        for dir_path in list(direct):
            kept = [entry for entry in direct[dir_path]
                    if id(entry) not in dropped]
            if len(kept) != len(direct[dir_path]):
                direct[dir_path] = kept
        flat = flat[:max_entries]
    return flat, direct, dirs


# ---------------------------------------------------------------------------
# 3. Public scan API
# ---------------------------------------------------------------------------

def scan_root(root: str, max_entries: int = MAX_SCAN_ENTRIES) -> list:
    """Walk the root tree and return the list of media files (sorted by name).

    Each entry carries ``name_l`` (``name.lower()``), precomputed once here
    so the hot filter/sort paths in ``get_gallery()`` never call
    ``.lower()`` again."""
    flat, _direct, _dirs = _walk_full(root, max_entries)
    return flat


def prescan(root: str) -> None:
    """Start a background scan of ``root`` (perf M3).

    Called at server startup, where the root is already known: the first
    ``/api/gallery`` request then usually finds a ready scan instead of
    running ``scan_root()`` in its own request thread (seconds of pure
    wait on big roots).  No-ops when a scan is already in flight."""
    _rescan_async(root)


# ---------------------------------------------------------------------------
# 4. Request path: filtering, sorting, pagination
# ---------------------------------------------------------------------------

def get_gallery(root: str, filter_text: str = "", offset: int = 0,
                limit: int = 300, sort: str = "name", direction: int = 1,
                kind: str = "all") -> tuple:
    """Return (entries_page, total). Uses the in-memory scan cache.

    Sorting, text filtering and the media-type filter are applied to the
    *entire* set before pagination, so every page is ordered and filtered
    consistently. The filter+sort result is cached per
    (entries, filter, kind, sort, direction), so page fetches that differ
    only by ``offset`` (infinite scroll) are a plain slice.

    `direction` is 1 (ascending) or -1 (descending); `kind` is
    all | image | video; `filter_text` is matched case-insensitively
    against each file name."""
    now = time.time()
    cache_ttl = float(get_config().get("scan_ttl", 60))
    entries, scan_gen = _load_entries(root, now, cache_ttl)

    filter_lower = filter_text.lower() if filter_text else ""
    key = (scan_gen, filter_lower, kind, sort, direction)
    # H2 fix: all OrderedDict access under _sort_cache_lock. Two threads
    # may compute the same missing key concurrently — harmless (same value,
    # last insert wins); the lock only guards the dict's internals.
    with _sort_cache_lock:
        ordered = _sort_cache.get(key)
        if ordered is not None:
            _sort_cache.move_to_end(key)   # LRU touch (perf M1)
    if ordered is None:
        filtered = entries
        if filter_lower:
            filtered = [entry for entry in filtered
                        if filter_lower in entry["name_l"]]
        if kind in ("image", "video"):
            filtered = [entry for entry in filtered
                        if entry.get("kind") == kind]
        if sort == "duration":
            # Lengths live in the side cache (durations.db), not in the scan
            # entries: resolve the filtered video set first (DB hit, or a
            # probe — the background warmer has usually filled it by then),
            # then sort enriched COPIES so the shared scan state stays
            # untouched.  Videos without a resolvable length keep no "dur"
            # key and sort as -1 (clustered, direction-flipped).
            # M2: only a bounded batch of the misses is probed here — the
            # request thread must not wait for a full-library probe on a
            # cold durations.db (see _DUR_REQUEST_PROBE_MAX).
            dur_map = ensure_durations(
                [(entry["rel"], full_path(root, entry["rel"]), entry["mtime"])
                 for entry in filtered if entry.get("kind") == "video"],
                probe_limit=_DUR_REQUEST_PROBE_MAX)
            filtered = [{**entry, "dur": dur_map[entry["rel"]]}
                        if entry["rel"] in dur_map else entry
                        for entry in filtered]
        ordered = sort_gallery(filtered, sort, direction)
        with _sort_cache_lock:
            while len(_sort_cache) >= _SORT_CACHE_MAX:
                # evict the single oldest key (perf M1) — the old clear()
                # dropped the hot unfiltered result after 64 distinct
                # filters (hits move keys to the end, so first = LRU)
                _sort_cache.popitem(last=False)
            _sort_cache[key] = ordered

    total = len(ordered)
    offset = max(0, min(int(offset), total))
    limit = max(1, min(int(limit), 2000))
    page = ordered[offset:offset + limit]
    # dur rides along from the side cache for the video cards — cache hits
    # only, never a probe in this hot path (the client batch-fetches the
    # rest via POST /api/durations).  sort=duration pages are already
    # enriched above.  name_l stays internal bookkeeping.
    known_dur = get_many([(entry["rel"], entry["mtime"]) for entry in page
                          if entry.get("kind") == "video"
                          and "dur" not in entry])
    wire_page = []
    for entry in page:
        item = {k: v for k, v in entry.items() if k != "name_l"}
        if "dur" not in item:
            dur = known_dur.get(entry["rel"])
            if dur is not None:
                item["dur"] = dur
        wire_page.append(item)
    return wire_page, total


def clear_scan_cache() -> None:
    """Drop the in-memory scan state and delete the on-disk cache file.

    Called when the root changes. A background write already in flight may
    recreate the file; a load for the new root treats the old-root cache as
    unusable, so that is harmless."""
    global _mem, _own_write_mtime
    with _mem_lock:
        _mem = None
    _clear_sort_cache()
    cancel_warm()          # a duration pass for the old root must not outlive it
    cancel_thumb_warm()    # ditto for the thumbnail warm pass
    try:
        os.remove(SCAN_CACHE_PATH)
    except OSError:
        pass
    _own_write_mtime = None


def sort_gallery(entries: list, sort_key: str, direction: int) -> list:
    """Sort the (cached) gallery list without mutating it.

    `sort_key` is name | size | ctime | kind | duration; `direction` is 1
    (ascending) or -1 (descending).  "duration" sorts videos by their
    length in seconds; entries without a known length (images, probe
    failures) cluster at -1 and flip with the direction — the same rule
    the client applies in cmpEntries()."""
    if sort_key == "size":
        entries = sorted(entries,
                         key=lambda entry: (entry.get("size") or 0, entry["name_l"]))
    elif sort_key == "ctime":
        entries = sorted(entries, key=lambda entry: (
            (entry.get("ctime") or entry.get("mtime") or 0), entry["name_l"]))
    elif sort_key == "kind":
        entries = sorted(entries,
                         key=lambda entry: (entry.get("kind") or "", entry["name_l"]))
    elif sort_key == "duration":
        entries = sorted(entries,
                         key=lambda entry: (entry.get("dur") or -1, entry["name_l"]))
    else:  # name
        entries = sorted(entries, key=lambda entry: entry["name_l"])
    if direction < 0:
        entries = entries[::-1]
    return entries


# ---------------------------------------------------------------------------
# 5. On-disk cache (restart optimization) — read/write helpers
# ---------------------------------------------------------------------------

def get_cache_file_mtime() -> float | None:
    """mtime of the on-disk scan cache, or None when it doesn't exist."""
    try:
        return os.stat(SCAN_CACHE_PATH).st_mtime
    except OSError:
        return None


def _load_disk_cache() -> dict | None:
    """Read the on-disk scan cache.

    Returns a fresh state dict ({root, t, entries, direct, dirs, mtime,
    _gen}) or None when the file is missing, unreadable, or not a v3
    cache.  The flat entry list is re-derived from the per-dir maps."""
    global _gen
    try:
        with open(SCAN_CACHE_PATH, "r", encoding="utf-8") as cache_file:
            cache = json.load(cache_file)
    except Exception:
        return None
    if (not isinstance(cache, dict) or cache.get("v") != CACHE_VERSION
            or not isinstance(cache.get("root"), str) or not cache.get("root")
            or not isinstance(cache.get("direct"), dict)):
        return None
    direct = {}
    for dir_path, dir_entries in cache["direct"].items():
        if not isinstance(dir_path, str) or not isinstance(dir_entries, list):
            return None
        cleaned = []
        for entry in dir_entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("rel"), str):
                return None
            # defensive: a hand-edited file must not lack the precomputed key
            entry.setdefault("name_l", str(entry.get("name", "")).lower())
            cleaned.append(entry)
        direct[dir_path] = cleaned
    raw_dirs = cache.get("dirs")
    if not isinstance(raw_dirs, dict):
        raw_dirs = {}
    dirs = {dir_path: dir_mtime
            for dir_path, dir_mtime in raw_dirs.items()
            if isinstance(dir_path, str) and isinstance(dir_mtime, int)}
    flat = [entry for dir_entries in direct.values() for entry in dir_entries]
    flat.sort(key=lambda entry: entry["name_l"])
    try:
        t = float(cache.get("t", 0))
    except (TypeError, ValueError):
        return None
    with _mem_lock:
        _gen += 1
        gen = _gen
    return {"root": cache["root"], "t": t, "entries": flat,
            "direct": direct, "dirs": dirs,
            "mtime": get_cache_file_mtime(), "_gen": gen}


def _schedule_disk_write() -> None:
    """Queue a background write of the current in-memory scan cache.

    Debounced: at most one writer thread runs at a time; a scan that lands
    while a write is in flight is picked up by the writer's completion
    check (the stale payload is dropped in favour of the newer state).
    The snapshot is a shallow dict copy; the incremental rescan never
    mutates a previous state's per-dir dict or lists in place, so the
    writer always sees a consistent view."""
    global _write_queued
    with _write_lock:
        if _write_queued:
            return
        _write_queued = True
    with _mem_lock:
        snapshot = dict(_mem) if _mem is not None else None
    if snapshot is None:
        with _write_lock:
            _write_queued = False
        return
    threading.Thread(target=_write_disk_worker, daemon=True,
                     name="gallery-cache-write",
                     args=(snapshot["root"], snapshot["t"],
                           snapshot["direct"], snapshot["dirs"],
                           snapshot["_gen"])).start()


def _write_disk_worker(root: str, t: float, direct: dict, dirs: dict,
                       gen: int) -> None:
    """Background ``json.dump`` of the scan cache (atomic via a .part file).

    A ~560 ms ``json.dump`` must never sit in the request path, so this
    runs on a worker thread. Compact separators (perf M6) keep the file
    ~9 % smaller and the dump ~10 % faster than the default. If the
    in-memory state changed while the write was in flight, the *current*
    state is written next instead."""
    global _write_queued, _own_write_mtime
    try:
        ensure_cache_dirs()
        tmp_path = SCAN_CACHE_PATH + ".part"
        with open(tmp_path, "w", encoding="utf-8") as cache_file:
            json.dump({"v": CACHE_VERSION, "root": root, "t": t,
                       "dirs": dirs, "direct": direct},
                      cache_file, separators=(",", ":"))
        # M2: publish our write's mtime BEFORE the rename so a concurrent
        # reader can never mistake our own write for an external change
        # (os.replace preserves the file's mtime, so the post-rename stat
        # would have been identical).
        written_mtime = os.stat(tmp_path).st_mtime
        _own_write_mtime = written_mtime
        os.replace(tmp_path, SCAN_CACHE_PATH)
    except Exception as exc:
        log_error("[SCAN] cache write failed: %r" % (exc,))
        with _write_lock:
            _write_queued = False
        return
    with _mem_lock:
        current = _mem
        if current is not None and current["_gen"] == gen:
            current["mtime"] = written_mtime   # our own write — do not mistake
            current = None                     # it for an external file change
        elif current is not None:
            current = dict(current)            # a newer scan replaced us
    if current is not None:
        _write_queued = True                   # keep the slot, write newer state
        threading.Thread(target=_write_disk_worker, daemon=True,
                         name="gallery-cache-write",
                         args=(current["root"], current["t"],
                               current["direct"], current["dirs"],
                               current["_gen"])).start()
        return
    with _write_lock:
        _write_queued = False


def _rescan_async(root: str) -> None:
    """Start at most one background re-scan of ``root`` (stale-while-revalidate)."""
    global _rescan_in_flight
    with _rescan_lock:
        if _rescan_in_flight:
            return
        _rescan_in_flight = True
    threading.Thread(target=_rescan_worker, args=(root,), daemon=True,
                     name="gallery-rescan").start()


def _rescan_worker(root: str) -> None:
    """Background re-scan body: incremental when possible, full otherwise,
    then install the new state and schedule the disk write."""
    global _rescan_in_flight, _mem, _gen
    try:
        with _mem_lock:
            prev = _mem
        flat = None
        direct = None
        dirs = None
        if (prev is not None and prev["root"] == root
                and isinstance(prev.get("direct"), dict) and prev["direct"]
                and isinstance(prev.get("dirs"), dict)):
            try:
                # incremental: re-walk only what changed (perf H3)
                flat, direct, dirs = _rescan_incremental(
                    root, prev["direct"], prev["dirs"])
            except Exception as exc:
                log_error(
                    "[SCAN] incremental rescan failed, doing full rescan: %r"
                    % (exc,))
        if flat is None:
            flat, direct, dirs = _walk_full(root)
        t = time.time()
        with _mem_lock:
            if _mem is not None and _mem["root"] != root:
                return          # root changed while scanning — drop the result
            _gen += 1
            _mem = {"root": root, "t": t, "entries": flat,
                    "direct": direct, "dirs": dirs,
                    "mtime": get_cache_file_mtime(), "_gen": _gen}
            scan_gen = _gen
        _clear_sort_cache()
        _schedule_disk_write()
        start_warm(root, flat, scan_gen)   # fill the duration DB in the background
        start_thumb_warm(root, flat, scan_gen)   # fill the thumb cache too
        sweep_thumb_cache()   # M3: prune orphaned thumbs (rate-gated, this thread)
    except Exception as exc:
        log_error("[SCAN] background rescan failed: %r" % (exc,))
    finally:
        with _rescan_lock:
            _rescan_in_flight = False


def _load_entries(root: str, now: float, ttl: float) -> tuple:
    """Return (parsed in-memory entry list, scan generation) for ``root``.

    The generation is unique per installed scan state; callers use it to key
    per-scan caches (see ``_sort_cache``). It is read together with the entry
    list under ``_mem_lock``, so the two can never drift apart.

    Precedence: fresh in-memory state → in-memory state (stale: served now,
    background re-scan) → on-disk cache (restart optimization, same stale
    handling) → synchronous full scan (first run, unknown root, or the
    cache file was removed/rewritten externally)."""
    global _mem, _gen
    with _mem_lock:
        mem = _mem
    if mem is not None and mem["root"] == root:
        file_mtime = get_cache_file_mtime()
        if file_mtime != mem["mtime"]:
            if file_mtime is not None and file_mtime == _own_write_mtime:
                # M2: this is our own debounced writer, not an external
                # change — adopt the new stamp and keep serving from memory
                # instead of re-parsing the whole cache file.
                with _mem_lock:
                    if _mem is mem:
                        mem["mtime"] = file_mtime
            else:
                # the file changed under us (external write or deletion) —
                # re-derive the state from disk below
                with _mem_lock:
                    _mem = None
                _clear_sort_cache()
                mem = None
        if mem is not None:
            if now - mem["t"] < ttl:
                return mem["entries"], mem["_gen"]
            _rescan_async(root)        # stale-while-revalidate
            return mem["entries"], mem["_gen"]

    disk = _load_disk_cache()
    if disk is None or disk["root"] != root:
        # nothing to serve (or the cache belongs to another root): the first
        # request for this root pays the full scan — same as before the
        # perf pass, minus the synchronous json.dump.
        entries, direct, dirs = _walk_full(root)
        t = time.time()
        with _mem_lock:
            _gen += 1
            _mem = {"root": root, "t": t, "entries": entries,
                    "direct": direct, "dirs": dirs,
                    "mtime": get_cache_file_mtime(), "_gen": _gen}
            gen = _gen
        _clear_sort_cache()
        _schedule_disk_write()
        start_warm(root, entries, gen)
        start_thumb_warm(root, entries, gen)
        return entries, gen

    with _mem_lock:
        _mem = disk
    _clear_sort_cache()
    if now - disk["t"] < ttl:
        # A restart with a warm scan cache never re-scans — kick the
        # background duration pass off here instead, so the DB keeps
        # filling after a restart too (the stale branch refreshes via
        # _rescan_async, whose worker warms the new state itself).
        start_warm(root, disk["entries"], disk["_gen"])
        start_thumb_warm(root, disk["entries"], disk["_gen"])
        return disk["entries"], disk["_gen"]
    _rescan_async(root)                # stale on-disk cache: serve + refresh
    return disk["entries"], disk["_gen"]
