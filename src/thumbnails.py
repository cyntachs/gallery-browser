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
from typing import Optional

from .config import (
    THUMB_DIR,
    MAX_THUMB_BYTES,
    ensure_cache_dirs,
    is_nonempty_file,
)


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
        # explicitly ("-f", "image2") — exactly as preview.py does.
        part_path = thumb_path + ".part"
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
                       + extra_args + ["-frames:v", "1", "-q:v", "7", "-f", "image2",
                                      part_path])
            else:
                cmd = ([FFMPEG, "-y", "-i", full_path]
                       + extra_args + ["-frames:v", "1", "-q:v", "7", "-f", "image2",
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

def get_thumb_cache_path(rel_path: str, size: int, mtime: float,
                         width: int, kind: str) -> str:
    """Deterministic cache path for a thumbnail of `rel_path` at `width`
    (same inputs always give the same file — content-independent cache)."""
    ensure_cache_dirs()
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
