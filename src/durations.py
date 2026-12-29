"""Gallery Browser — video duration index (src/durations.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : ffprobe-backed video duration cache (SQLite) + probe-on-demand API.
Requires: Python 3.12+ (standard library only); optional: ffprobe on PATH
          (every call degrades gracefully without it)

Video lengths deliberately live OUTSIDE the scan cache: probing every video
at scan time would turn the (incremental) re-scan into thousands of ffprobe
spawns.  Instead the lengths live in their own SQLite database
(``cache/durations.db``, keyed by rel path + file mtime — the same
content-independent invalidation the thumbnail cache uses) and are filled
lazily from three directions:

* ``POST /api/durations`` — the client batch-posts the videos of the cards
  it renders; fresh DB rows answer instantly, missing/stale ones are probed
  in parallel (under the shared GENERATE_SEM, so duration work can never
  exceed the process-wide ffmpeg concurrency cap) and checkpointed;
* ``sort=duration`` — get_gallery() resolves the whole filtered video set
  before sorting, so that request probes its own misses (usually none: the
  warmer below has typically filled the DB by then);
* ``start_warm()`` — a low-priority background pass (ONE thread probing one
  video at a time — strictly behind anything the user is looking at) that
  fills the DB after every scan and prunes rows whose files are gone.

The mtime column makes invalidation automatic: a replaced file's row is
stale and re-probed on the next touch.  Access comes from ThreadingHTTPServer
handler threads and the warmer thread, so connections are per-thread
(``threading.local``) and the DB runs in WAL mode with a busy timeout — the
stdlib sqlite3 needs no further locking for that pattern.  Every entry point
degrades to "no durations" on any failure (convention 10).
"""

from __future__ import annotations

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from .config import DURATIONS_DB_PATH, ensure_cache_dirs
from .log import log_error
from .thumbnails import FFPROBE, GENERATE_SEM, probe_duration


# ---------------------------------------------------------------------------
# 1. Constants & shared state
# ---------------------------------------------------------------------------

# Per-request batch cap for POST /api/durations (the client chunks to match):
# bounds how much probing a single request can trigger.
BATCH_MAX: int = 400

# Rows checkpointed per upsert while probing (bounds write transactions).
_UPSERT_CHUNK: int = 50

# On-demand probing: a small fixed pool feeding the shared GENERATE_SEM —
# a 200-video batch would otherwise probe serially (~10 s); with the pool
# the wall time drops roughly by the worker count while ffprobe concurrency
# stays capped process-wide by the semaphore.
_PROBE_WORKERS: int = 8
_PROBE_CHUNK: int = 500     # futures submitted per wave (bounds memory)

# Warmer bookkeeping: every start_warm()/cancel_warm() bumps _warm_gen; a
# running pass compares its captured token between videos and aborts when
# superseded — a root change or a newer scan must never let an old pass
# probe stale paths or prune against a stale view.  _warm_last_gen makes a
# scan state warm at most once (the disk-cache and rescan paths can both
# land on the same state).
_warm_lock: threading.Lock = threading.Lock()
_warm_gen: int = 0
_warm_last_gen: int | None = None

_local = threading.local()
_executor: ThreadPoolExecutor | None = None
_executor_lock: threading.Lock = threading.Lock()


# ---------------------------------------------------------------------------
# 2. Connection & schema
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    """This thread's connection to the durations DB (created on first use).

    WAL + busy timeout: handler threads and the warmer may read/write
    concurrently; WAL lets readers run during writes, and the busy timeout
    makes a writer wait briefly instead of failing when two writes collide.
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        return conn
    ensure_cache_dirs()
    conn = sqlite3.connect(DURATIONS_DB_PATH, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("CREATE TABLE IF NOT EXISTS durations"
                 " (rel TEXT PRIMARY KEY, mtime INTEGER NOT NULL,"
                 " dur REAL NOT NULL)")
    conn.commit()
    _local.conn = conn
    return conn


def full_path(root: str, rel: str) -> str:
    """Absolute path of a root-relative "/"-separated rel path."""
    return os.path.join(root, rel.replace("/", os.sep))


# ---------------------------------------------------------------------------
# 3. Read / write API (all degrade to empty/no-op on DB failures)
# ---------------------------------------------------------------------------

def get_many(pairs: list) -> dict:
    """{rel: dur} for every (rel, mtime) pair whose DB row is fresh.

    A row whose mtime differs (the file was replaced) counts as a miss:
    the caller re-probes and upserts.  Chunked to stay under SQLite's
    bound on host parameters per statement."""
    if not pairs:
        return {}
    try:
        conn = _connect()
        result: dict = {}
        for i in range(0, len(pairs), BATCH_MAX):
            chunk = pairs[i:i + BATCH_MAX]
            rows = conn.execute(
                "SELECT rel, dur, mtime FROM durations WHERE rel IN ("
                + ",".join(["?"] * len(chunk)) + ")",
                [rel for rel, _mtime in chunk]).fetchall()
            by_rel = {rel: (dur, mtime) for rel, dur, mtime in rows}
            for rel, mtime in chunk:
                row = by_rel.get(rel)
                if row is not None and row[1] == mtime:
                    result[rel] = row[0]
        return result
    except Exception as exc:
        log_error("[DUR] durations DB read failed: %r" % (exc,), "DUR")
        return {}


def upsert_batch(rows: list) -> None:
    """Write (rel, mtime, dur) rows in one transaction (INSERT OR REPLACE)."""
    if not rows:
        return
    try:
        conn = _connect()
        conn.executemany("INSERT OR REPLACE INTO durations (rel, mtime, dur)"
                         " VALUES (?, ?, ?)", rows)
        conn.commit()
    except Exception as exc:
        log_error("[DUR] durations DB write failed: %r" % (exc,), "DUR")


def prune(keep_rels: set) -> None:
    """Drop rows whose rel is not in `keep_rels` (files deleted or renamed
    away).  Only called by the warmer after a COMPLETE pass — a superseded
    or failed pass must never prune against a partial view of the library.
    The stale set is computed in Python: a chunked DELETE ... NOT IN would
    be wrong, since each chunk would drop the other chunks' rows."""
    try:
        conn = _connect()
        stale = [rel for (rel,) in conn.execute(
            "SELECT rel FROM durations").fetchall() if rel not in keep_rels]
        for i in range(0, len(stale), BATCH_MAX):
            chunk = stale[i:i + BATCH_MAX]
            conn.execute("DELETE FROM durations WHERE rel IN ("
                         + ",".join(["?"] * len(chunk)) + ")", chunk)
        conn.commit()
    except Exception as exc:
        log_error("[DUR] durations DB prune failed: %r" % (exc,), "DUR")


# ---------------------------------------------------------------------------
# 4. Probing — on-demand batches (shared semaphore) + the low-priority warmer
# ---------------------------------------------------------------------------

def _get_executor() -> ThreadPoolExecutor:
    """The lazily-created shared probe pool (concurrent.futures shuts the
    workers down cleanly at interpreter exit)."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=_PROBE_WORKERS, thread_name_prefix="duration-probe")
        return _executor


def _probe_one(item: tuple):
    """(rel, full, mtime) → (rel, mtime, dur) or None.  Never raises.
    The ffprobe spawn runs under the shared GENERATE_SEM so duration work
    respects the process-wide ffmpeg concurrency cap (same as posters)."""
    rel, full, mtime = item
    try:
        with GENERATE_SEM:
            duration = probe_duration(full)
    except Exception:
        return None
    if duration is not None and duration > 0:
        return rel, mtime, duration
    return None


def ensure_durations(items: list, probe_limit: int | None = None) -> dict:
    """Resolve durations for (rel, full, mtime) items, probing the misses.

    Returns {rel: seconds} for every item it could resolve — fresh DB hits
    plus successful probes; unresolvable videos (no ffprobe, corrupt file,
    vanished) are simply absent.  Probing runs in parallel on the shared
    pool under GENERATE_SEM, in waves of _PROBE_CHUNK, checkpointing the DB
    after each wave so even an interrupted pass keeps its results.

    `probe_limit` bounds how many MISSING items are probed (None = all of
    them).  DB hits are always resolved regardless of the limit — only the
    probing is capped.  The gallery request path uses it so one
    /api/gallery?sort=duration call cannot monopolise the probe pool on a
    cold library (review M2); the POST /api/durations endpoint passes no
    limit (its batch is already capped by BATCH_MAX)."""
    if not items or not FFPROBE:
        return {}
    result = get_many([(rel, mtime) for rel, _full, mtime in items])
    missing = [item for item in items if item[0] not in result]
    if not missing:
        return result
    if probe_limit is not None:
        missing = missing[:probe_limit]
    executor = _get_executor()
    for i in range(0, len(missing), _PROBE_CHUNK):
        wave = missing[i:i + _PROBE_CHUNK]
        rows: list = []
        for future in as_completed([executor.submit(_probe_one, item)
                                    for item in wave]):
            resolved = future.result()
            if resolved is not None:
                rel, mtime, duration = resolved
                result[rel] = duration
                rows.append((rel, mtime, duration))
                if len(rows) >= _UPSERT_CHUNK:
                    upsert_batch(rows)
                    rows = []
        upsert_batch(rows)      # empty call = no-op; flushes the wave's tail
    return result


def start_warm(root: str, entries: list, scan_gen: int) -> None:
    """Start (or supersede) the low-priority background duration pass for a
    freshly installed scan state.

    `entries` is the scan's flat entry list and `scan_gen` its unique
    generation: a generation is only ever warmed once, and every new pass
    supersedes the previous one.  No-op without ffprobe or videos."""
    global _warm_gen, _warm_last_gen
    if not FFPROBE or not entries:
        return
    videos = [(entry["rel"], entry["mtime"])
              for entry in entries if entry.get("kind") == "video"]
    if not videos:
        return
    with _warm_lock:
        if scan_gen == _warm_last_gen:
            return                  # this scan state is already warmed
        _warm_last_gen = scan_gen
        _warm_gen += 1
        gen = _warm_gen
    threading.Thread(target=_warm_worker, args=(root, gen, videos),
                     daemon=True, name="duration-warm").start()


def cancel_warm() -> None:
    """Supersede any in-flight warm pass (called on root change)."""
    global _warm_gen
    with _warm_lock:
        _warm_gen += 1


def _warm_worker(root: str, gen: int, videos: list) -> None:
    """Background pass body: probe what the DB doesn't know (one ffprobe at
    a time — strictly lower priority than user-facing work), checkpoint
    every _UPSERT_CHUNK results, then prune rows whose files are gone.
    Aborts silently between videos when superseded."""
    try:
        known = get_many(videos)
        missing = [(rel, mtime) for rel, mtime in videos if rel not in known]
        rows: list = []
        for rel, mtime in missing:
            if _current_gen() != gen:
                return              # superseded — never prune a partial view
            try:
                duration = probe_duration(full_path(root, rel))
            except Exception:
                duration = None
            if duration is not None and duration > 0:
                rows.append((rel, mtime, duration))
                if len(rows) >= _UPSERT_CHUNK:
                    upsert_batch(rows)
                    rows = []
        if _current_gen() != gen:
            return
        upsert_batch(rows)
        prune({rel for rel, _mtime in videos})
    except Exception as exc:
        log_error("[DUR] background warm pass failed: %r" % (exc,), "DUR")


def _current_gen() -> int:
    with _warm_lock:
        return _warm_gen