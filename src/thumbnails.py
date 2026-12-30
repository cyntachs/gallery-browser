"""Gallery Browser — thumbnail & poster generation (src/thumbnails.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : JPEG thumbnail / video poster-frame generation via ffmpeg.
Requires: Python 3.8+ (standard library only); optional: ffmpeg + ffprobe
          on PATH (every call degrades gracefully without them)

Everything degrades gracefully when ffmpeg / ffprobe are not on PATH:
the server simply serves the original file for images, and video tiles
fall back to the in-browser hover preview.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Optional

from .config import (
    THUMB_DIR,
    MAX_THUMB_BYTES,
    MAX_ARTIFACT_AGE_DAYS,
    get_config,
    is_nonempty_file,
    prune_stale_artifacts,
)
from .log import log_error


# ---------------------------------------------------------------------------
# 1. Global constants & configuration
# ---------------------------------------------------------------------------

# resolved once at import time; None → the whole module is inert
FFMPEG: Optional[str] = shutil.which("ffmpeg")
FFPROBE: Optional[str] = shutil.which("ffprobe")

# M3: fixed-size lock pool instead of a per-output-path dict that grew
# without bound (one Lock per unique path, never evicted). Two threads
# generating the same thumb still serialise on the same lock; distinct
# paths that share a slot merely serialise too — harmless, since ffmpeg
# work is already capped process-wide by the semaphore below.
_LOCK_POOL_SIZE = 64
_thumb_lock_pool: list = [threading.Lock() for _ in range(_LOCK_POOL_SIZE)]

# Process-wide cap on concurrent ffprobe+ffmpeg work (perf review H4):
# /thumb misses used to run the probe+encode inline in the request thread,
# so a cold page of tiles (browsers allow 6 concurrent connections per
# origin, per tab) could spawn unbounded ffmpeg processes and saturate
# CPU/disk — and everything else (pagination, status polls, other tiles)
# queued behind them on the browser's connection pool. The semaphore bounds
# generation to 2 x the CPU count regardless of how many tabs are open;
# the requests that can't run yet simply wait on an idle handler thread.
# Public: durations.py probes video lengths under the SAME cap, so the
# total ffmpeg/ffprobe concurrency stays bounded process-wide.
# No deadlock: locks are only ever taken in the order
# per-output lock -> this semaphore.
GENERATE_SEM: threading.BoundedSemaphore = threading.BoundedSemaphore(
    max(2, 2 * (os.cpu_count() or 2)))

# The thumbnail cache directory only needs creating once per process.  It
# is touched from the request path (get_thumb_cache_path() runs per /thumb
# miss and per warm job), so it must stay a cheap no-op after first use
# instead of an os.makedirs() syscall per call (review finding M5 — same
# pattern as preview.py's _ensure_comp_dir).  If the directory is removed
# out-of-band, generate_thumb()'s cold path recreates it, so generation
# still self-heals.
_thumb_dir_ready: bool = False
_thumb_dir_lock: threading.Lock = threading.Lock()

# Cache hygiene (review M3): the THUMB_DIR sweep runs at most once per
# _SWEEP_INTERVAL; the timestamp check is re-done under the lock so
# concurrent callers cannot pile up sweeps.
_SWEEP_INTERVAL: float = 6 * 3600.0   # seconds between THUMB_DIR sweeps
_last_sweep: float = 0.0              # time.time() of the last sweep
_sweep_lock: threading.Lock = threading.Lock()


# ---------------------------------------------------------------------------
# 2. Core logic
# ---------------------------------------------------------------------------

def generate_thumb(full_path: str, size: int, mtime: float,
                   width: int, kind: str) -> Optional[str]:
    """Create (or fetch from disk cache) a JPEG thumbnail of `full_path`.

    Returns the cache path, or None when generation is impossible
    (no ffmpeg, unreadable source, oversized output).  Never raises —
    every failure mode degrades to "no thumbnail" (convention 10).
    """
    if not FFMPEG:
        return None
    thumb_path = get_thumb_cache_path(full_path, size, mtime, width, kind)
    if is_nonempty_file(thumb_path):
        return thumb_path
    with _get_lock_for(thumb_path):
        if is_nonempty_file(thumb_path):
            return thumb_path
        # H3: encode into a side file and os.replace() it into place.  A
        # reader can then only ever see the old complete thumb or the new
        # complete one — never a half-written JPEG — and a crash mid-encode
        # leaves a .part artefact that is never served.  (Writing straight
        # to thumb_path let a killed ffmpeg poison the content-independent
        # cache key with a truncated file forever.)  A leftover zero-byte
        # thumb_path is simply replaced below.  The ".part" suffix hides the
        # ".jpg" extension, so the ffmpeg commands below name the muxer
        # explicitly ("-f", "image2", "-update", "1") — exactly as
        # preview.py does.
        part_path = thumb_path + ".part"
        # The cache dirs are created once at startup; if one is removed
        # out-of-band (cache cleanup, manual deletion) ffmpeg cannot create
        # its .part output inside a missing directory.  Recreate it here —
        # cold path only — so generation self-heals instead of failing
        # until restart.
        os.makedirs(THUMB_DIR, exist_ok=True)
        # Bounded concurrency for the expensive probe+encode (perf H4) —
        # see GENERATE_SEM.
        with GENERATE_SEM:
            # compute an explicit scale (avoids filtergraph comma-escaping
            # issues); one probe yields BOTH the dimensions and the
            # poster-frame seek point for videos (perf H2)
            scale: Optional[str] = None
            seek: str = "1"
            if kind == "video":
                probe = _probe_video(full_path)
                if probe:
                    src_width, src_height, duration = probe
                    if src_width and src_height:
                        scale = _compute_scale(width, src_width, src_height)
                    # mid-point seek avoids black first frames on
                    # variable-length intros (perf H2: same probe call)
                    if duration > 0.5:
                        seek = str(max(0.2, duration / 2.0))
            else:
                dimensions = probe_dimensions(full_path)
                if dimensions:
                    src_width, src_height = dimensions
                    scale = _compute_scale(width, src_width, src_height)

            extra_args = ["-vf", scale] if scale else []
            if kind == "video":
                # seek before -i for a fast poster frame (perf H3)
                cmd = ([FFMPEG, "-y", "-ss", seek, "-i", full_path]
                       + extra_args + ["-frames:v", "1", "-q:v", "7",
                                       "-f", "image2", "-update", "1",
                                       part_path])
            else:
                cmd = ([FFMPEG, "-y", "-i", full_path]
                       + extra_args + ["-frames:v", "1", "-q:v", "7",
                                       "-f", "image2", "-update", "1",
                                       part_path])

            try:
                _run(cmd, timeout=20)
            except Exception:
                pass          # generation failed → fall through to the stat
        # Accept the result only if it exists and has a sane size — a
        # truncated/oversized artefact is worse than no thumbnail.
        try:
            part_stats = os.stat(part_path)
        except OSError:
            part_stats = None
        if part_stats is not None and 0 < part_stats.st_size < MAX_THUMB_BYTES:
            try:
                os.replace(part_path, thumb_path)
                return thumb_path
            except OSError:
                pass      # destination busy (e.g. a reader holding it on
                          # Windows): next request regenerates cleanly
        try:
            os.remove(part_path)
        except OSError:
            pass
        return None


# ---------------------------------------------------------------------------
# 3. Utility functions / helpers
# ---------------------------------------------------------------------------

def _ensure_thumb_dir() -> None:
    """Create the thumbnail cache directory once per process (see the
    comment on _thumb_dir_ready above).  Replaces the per-call
    ensure_cache_dirs() in get_thumb_cache_path() — that ran an
    os.makedirs() syscall on every thumbnail cache lookup (M5).  Direct
    os.makedirs (like preview.py's _ensure_comp_dir) so the module's own
    THUMB_DIR binding is what gets created."""
    global _thumb_dir_ready
    if _thumb_dir_ready:
        return
    with _thumb_dir_lock:
        if _thumb_dir_ready:
            return
        os.makedirs(THUMB_DIR, exist_ok=True)
        _thumb_dir_ready = True


def get_thumb_cache_path(rel_path: str, size: int, mtime: float,
                         width: int, kind: str) -> str:
    """Deterministic cache path for a thumbnail of `rel_path` at `width`
    (same inputs always give the same file — content-independent cache)."""
    _ensure_thumb_dir()   # once per process (M5), not a syscall per lookup
    digest = hashlib.sha1(
        f"{rel_path}|{size}|{int(mtime)}|{width}|{kind}".encode("utf-8")
    ).hexdigest()
    return os.path.join(THUMB_DIR, digest + ".jpg")


def _run(cmd: list, timeout: int) -> subprocess.CompletedProcess:
    """Run a subprocess, discarding both output streams (convention 11:
    no debug output from spawned tools) and never raising on a
    non-zero exit code — callers judge success by their own artefact."""
    return subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=timeout, check=False)


def _get_lock_for(path: str) -> threading.Lock:
    """Lock for an output path (fixed pool — M3, bounded memory)."""
    return _thumb_lock_pool[hash(path) % _LOCK_POOL_SIZE]


def _compute_scale(width: int, src_width: int, src_height: int) -> Optional[str]:
    """An ffmpeg `scale=W:H` argument that fits the source into `width`
    while preserving aspect ratio and even (YUV420-compatible) sizes,
    or None when the source is already small enough to pass through."""
    target_width = min(width, src_width) & ~1
    if target_width >= 2 and target_width != (src_width & ~1):
        target_height = max(2, int(src_height * target_width / src_width) & ~1)
        return f"scale={target_width}:{target_height}"
    return None


def probe_dimensions(path: str) -> Optional[tuple]:
    """Return (width, height) of the first video/image stream, or None."""
    if not FFPROBE:
        return None
    try:
        probe_result = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0",
             path],
            stdout=subprocess.PIPE, timeout=10, check=False)
        parts = probe_result.stdout.decode().strip().split(",")
        if len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return None


def probe_duration(path: str) -> Optional[float]:
    """Duration in seconds of `path`'s media, or None when it can't be read.

    Container-level (format) duration first — what players report — with a
    fallback to the first stream that carries one.  Never raises: any
    ffprobe failure degrades to None (convention 10)."""
    if not FFPROBE:
        return None
    try:
        probe_result = subprocess.run(
            [FFPROBE, "-v", "error",
             "-show_entries", "format=duration:stream=duration",
             "-of", "json", path],
            stdout=subprocess.PIPE, timeout=10, check=False)
        data = json.loads(probe_result.stdout.decode())
    except Exception:
        return None
    duration = _positive_float((data.get("format") or {}).get("duration"))
    if duration is None:
        for stream in (data.get("streams") or []):
            duration = _positive_float(stream.get("duration"))
            if duration is not None:
                break
    return duration


def _positive_float(value) -> Optional[float]:
    """float(value) when it is a usable positive number, else None —
    ffprobe emits "N/A" for containers/streams without a duration."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _probe_video(path: str) -> Optional[tuple]:
    """One ffprobe call for a video: (width, height, duration) (perf H2).

    Replaces the two separate probes the video path used to pay for
    (stream width/height, then format=duration) — every video thumbnail
    used to pay the process spawn + file open twice.  A missing stream
    gives (None, None, duration); an unreadable file gives None."""
    if not FFPROBE:
        return None
    try:
        probe_result = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration",
             "-of", "json", path],
            stdout=subprocess.PIPE, timeout=10, check=False)
        data = json.loads(probe_result.stdout.decode())
        streams = data.get("streams") or []
        width = streams[0].get("width") if streams else None
        height = streams[0].get("height") if streams else None
        duration = float((data.get("format") or {}).get("duration") or 0)
        return width, height, duration
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 4. Background warm pass (low priority)
# ---------------------------------------------------------------------------

# Fills cache/thumbs/ after every installed scan state, so a page visit is
# almost always a cache hit instead of an inline ffmpeg run in the request
# thread.  Modeled directly on the duration warmer
# (durations.start_warm): ONE daemon thread encoding ONE artifact at a time
# under the shared GENERATE_SEM — strictly behind anything the user is
# looking at (combined with the duration warmer, background ffmpeg/ffprobe
# work stays at <= 2 concurrent processes against the 2 x cpu_count cap).
#
# Bookkeeping mirrors durations.py too: every start_thumb_warm()/
# cancel_thumb_warm() bumps _warm_gen; a running pass compares its captured
# token between items and aborts when superseded — a root change or a newer
# scan must never let an old pass encode stale paths.  _warm_last_gen makes
# a scan state warm at most once (the disk-cache and rescan paths can both
# land on the same state).
_warm_lock: threading.Lock = threading.Lock()
_warm_gen: int = 0
_warm_last_gen: int | None = None


def start_thumb_warm(root: str, entries: list, scan_gen: int) -> None:
    """Start (or supersede) the low-priority background thumbnail pass for
    a freshly installed scan state.

    `entries` is the scan's flat entry list and `scan_gen` its unique
    generation: a generation is only ever warmed once, and every new pass
    supersedes the previous one.  No-op without ffmpeg or entries.

    The job list runs in two waves — image thumbnails first, then video
    thumbnails (video posters pay a probe + decode, images are cheap), so
    the sharp tiles fill before the slowest artifact class starts.  Within
    a wave the scan order is kept.

    Images are warmed whenever downscaling is configured on: the client
    requests tiles with an explicit width (&w=, which makes /thumb
    downscale even small originals), so every image gets an artifact —
    including the small ones a bare /thumb would pass through."""
    global _warm_gen, _warm_last_gen
    if not FFMPEG or not entries:
        return
    config = get_config()
    downscale = bool(config.get("image_downscale"))
    width = int(config["thumb_width"])

    def _thumb_wanted(entry: dict) -> bool:
        # With image_downscale off, /thumb passes images through and no
        # artifact is ever generated for them; videos always need a poster.
        return entry.get("kind") != "image" or downscale

    jobs: list = []
    for kind in ("image", "video"):
        jobs += [entry for entry in entries
                 if entry.get("kind") == kind and _thumb_wanted(entry)]
    if not jobs:
        return
    with _warm_lock:
        if scan_gen == _warm_last_gen:
            return                  # this scan state is already warmed
        _warm_last_gen = scan_gen
        _warm_gen += 1
        gen = _warm_gen
    threading.Thread(target=_warm_worker, args=(root, gen, jobs, width),
                     daemon=True, name="thumb-warm").start()


def cancel_thumb_warm() -> None:
    """Supersede any in-flight warm pass (called on root change).

    The visibility-priority queue is cleared with it: jobs enqueued for the
    old root must not keep encoding stale paths after a root change."""
    global _warm_gen
    with _warm_lock:
        _warm_gen += 1
    with _prio_lock:
        _prio_queue.clear()
        _prio_pending.clear()


def sweep_thumb_cache() -> None:
    """Delete orphaned thumbnails so cache/thumbs/ cannot grow without
    bound (review M3).

    Every in-place file edit, every thumb_width change and every vanished
    file orphans the old artifact (the cache key embeds all of them), and
    nothing else ever removes it.  Deletion policy lives in
    config.prune_stale_artifacts(); this wrapper only adds the rate gate.

    Time-gated to at most one sweep per _SWEEP_INTERVAL (re-checked under
    the lock so concurrent callers cannot pile up), and never raises —
    called from the background rescan thread after each scan install."""
    global _last_sweep
    if time.time() - _last_sweep < _SWEEP_INTERVAL:
        return
    with _sweep_lock:
        # re-check under the lock: another thread may have swept already
        if time.time() - _last_sweep < _SWEEP_INTERVAL:
            return
        _last_sweep = time.time()
        prune_stale_artifacts(THUMB_DIR, MAX_ARTIFACT_AGE_DAYS * 86400)


# ---------------------------------------------------------------------------
# 5. Visibility-prioritized thumbnails
# ---------------------------------------------------------------------------
# A /thumb cache miss IS a visibility signal: the client only fetches the
# tiles it is showing, and keeps retrying them while they warm. api_thumb()
# therefore enqueues every miss here, deduplicated by cache path, and a
# dedicated worker drains the queue ahead of the scan-order warm pass — so
# what the user looks at fills in first while the rest of the library keeps
# warming in the background. Same conventions as the warm pass: request
# threads never run ffmpeg, and concurrency stays bounded by GENERATE_SEM.
#
# The queue is a LIFO stack (newest job pops first), not a FIFO: navigating
# from folder A to folder B enqueues B's jobs on top of A's remainder, so
# the view the user is looking at NOW wins over stale visibility signals.
# A repeat miss also bumps an already-queued job to the top, so pending
# jobs rise with recency while the client keeps retrying them.

PRIO_QUEUE_MAX = 512          # bounded; the low-priority pass covers the rest

_prio_lock: threading.Lock = threading.Lock()
_prio_queue: deque = deque()          # stack of cache-path keys, newest last
_prio_pending: dict = {}              # cache path -> job tuple (dedupe/bump)
_prio_running = False


def _ensure_prio_worker_locked() -> None:
    """Caller must hold _prio_lock.  CR-002: every append path ends here,
    so a queued job can never outlive its last worker — the worker retires
    by clearing the flag in the SAME lock hold as its final empty-stack
    observation, hence an append after that observation always spawns."""
    global _prio_running
    if _prio_queue and not _prio_running:
        _prio_running = True
        threading.Thread(target=_prio_worker, daemon=True,
                         name="thumb-prio").start()


def enqueue_thumb_priority(full_path: str, size: int, mtime: int,
                           width: int, kind: str) -> None:
    """Queue a high-priority thumbnail for a file the client is showing.

    LIFO stack: the newest visibility signal wins, so the folder the user
    is looking at NOW fills in before an older folder's leftovers. A repeat
    miss for an already-queued path bumps that job to the top — the client
    keeps retrying visible cards, so recency keeps pushing. Jobs currently
    being generated are left alone (the next retry hits the cache when the
    run lands). Deduplicated by cache path and bounded; never raises and
    never blocks the request thread. No-op without ffmpeg."""
    if not FFMPEG:
        return
    thumb_path = get_thumb_cache_path(full_path, size, mtime, width, kind)
    if is_nonempty_file(thumb_path):
        return
    job = (full_path, int(size), int(mtime), width, kind)
    with _prio_lock:
        if thumb_path in _prio_pending:
            if thumb_path in _prio_queue:
                # bump: rise to the stack top (queued, not in-flight —
                # in-flight jobs are not in the stack)
                _prio_queue.remove(thumb_path)
                _prio_queue.append(thumb_path)
            # else: already generating it — the next retry hits the cache
            # when the run lands; nothing to queue
        elif len(_prio_queue) < PRIO_QUEUE_MAX:
            _prio_pending[thumb_path] = job
            _prio_queue.append(thumb_path)
        # bounded; the low-priority pass covers the rest.  CR-002: every
        # append path ends with the worker guarantee in this same lock
        # hold, so a queued job can never be left without a worker.
        _ensure_prio_worker_locked()


def _prio_worker() -> None:
    """Drain the priority stack until empty, then retire (the next enqueue
    starts a fresh worker). The NEWEST queued job pops first, so the folder
    the user navigated to last fills in before older bursts. Stops between
    jobs when superseded (root change / new scan bumped _warm_gen — CR-004),
    dropping the stack exactly like cancel_thumb_warm(): lossless, because a
    rescan's low-priority pass re-covers every entry and the client's
    retries re-enqueue visible tiles."""
    global _prio_running
    with _warm_lock:
        gen = _warm_gen          # the token this worker is valid for
    try:
        while True:
            with _warm_lock:
                superseded = _warm_gen != gen
            if superseded:
                with _prio_lock:
                    _prio_queue.clear()
                    _prio_pending.clear()
                    # CR-004: retire in the same lock hold as the final
                    # observation — no stranding
                    _prio_running = False
                return
            with _prio_lock:
                if not _prio_queue:
                    # CR-002: flag cleared in the SAME lock hold as the
                    # empty observation (an enqueue paired with it spawns)
                    _prio_running = False
                    return
                thumb_path = _prio_queue.pop()
                full, size, mtime, width, kind = _prio_pending[thumb_path]
            try:
                # stat fresh: a file that vanished since the request is
                # skipped; a replaced file warms under the key /thumb will
                # compute for its CURRENT stamp instead of poisoning this one
                file_stats = os.stat(full)
                if not is_nonempty_file(thumb_path):
                    generate_thumb(full, file_stats.st_size,
                                   int(file_stats.st_mtime), width, kind)
            except Exception as exc:
                log_error("[THUMB] priority pass failed: %r" % (exc,), "THUMB")
            finally:
                with _prio_lock:
                    _prio_pending.pop(thumb_path, None)
    finally:
        with _prio_lock:
            _prio_running = False   # safety net for unexpected exits


def _warm_worker(root: str, gen: int, jobs: list, width: int) -> None:
    """Background pass body: generate one artifact at a time under the
    shared GENERATE_SEM.  Aborts silently between jobs when superseded —
    a stale pass must never encode paths that no longer exist."""
    try:
        for entry in jobs:
            with _warm_lock:
                superseded = _warm_gen != gen
            if superseded:
                return
            full = os.path.join(root, entry["rel"].replace("/", os.sep))
            try:
                # stat fresh: the cache key must match exactly what
                # /thumb would compute for the file's current state
                # (a file replaced since the scan warms under its new key
                # instead of poisoning the old one)
                file_stats = os.stat(full)
            except OSError:
                continue            # vanished since the scan — skip
            kind = entry.get("kind") or "image"
            generate_thumb(full, file_stats.st_size,
                           int(file_stats.st_mtime), width, kind)
    except Exception as exc:
        log_error("[THUMB] background warm pass failed: %r" % (exc,), "THUMB")
