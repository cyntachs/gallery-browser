"""Thumbnail / poster-frame generation via ffmpeg (optional dependency).

Everything degrades gracefully when ffmpeg / ffprobe are not on PATH:
the server simply serves the original file for images, and video tiles
fall back to the in-browser hover preview.
"""

import hashlib
import json
import os
import shutil
import subprocess
import threading

from .config import (
    THUMB_DIR,
    MAX_THUMB_BYTES,
    ensure_cache_dirs,
    nonempty_file,
)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

# per-output-file locks so two threads don't generate the same thumb twice
_thumb_locks = {}
_thumb_locks_guard = threading.Lock()

# Process-wide cap on concurrent ffprobe+ffmpeg work (perf review H4):
# /thumb misses used to run the probe+encode inline in the request thread,
# so a cold page of tiles (browsers allow 6 concurrent connections per
# origin, per tab) could spawn unbounded ffmpeg processes and saturate
# CPU/disk — and everything else (pagination, status polls, other tiles)
# queued behind them on the browser's connection pool. The semaphore bounds
# generation to 2 x the CPU count regardless of how many tabs are open;
# the requests that can't run yet simply wait on an idle handler thread.
# No deadlock: locks are only ever taken in the order
# per-output lock -> this semaphore.
_GENERATE_SEM = threading.BoundedSemaphore(
    max(2, 2 * (os.cpu_count() or 2)))


def thumb_cache_path(rel_path, size, mtime, width, kind):
    """Deterministic cache path for a thumbnail of `rel_path` at `width`."""
    ensure_cache_dirs()
    digest = hashlib.sha1(
        f"{rel_path}|{size}|{int(mtime)}|{width}|{kind}".encode("utf-8")).hexdigest()
    return os.path.join(THUMB_DIR, digest + ".jpg")


def _run(cmd, timeout):
    return subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=timeout, check=False)


def _thumb_lock_for(path):
    """Per-output-path lock (created on first use)."""
    with _thumb_locks_guard:
        lock = _thumb_locks.get(path)
        if lock is None:
            lock = threading.Lock()
            _thumb_locks[path] = lock
        return lock


def _probe_wh(path):
    """Return (width, height) of the first video/image stream, or None."""
    if not FFPROBE:
        return None
    try:
        probe_result = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
            stdout=subprocess.PIPE, timeout=10, check=False)
        parts = probe_result.stdout.decode().strip().split(",")
        if len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return None


def _probe_video_info(path):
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


def generate_thumb(full_path, size, mtime, width, kind):
    """Create (or fetch from disk cache) a JPEG thumbnail.
    Returns the cache path, or None when generation is impossible."""
    if not FFMPEG:
        return None
    thumb_path = thumb_cache_path(full_path, size, mtime, width, kind)
    if nonempty_file(thumb_path):
        return thumb_path
    with _thumb_lock_for(thumb_path):
        if nonempty_file(thumb_path):
            return thumb_path
        if os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except OSError:
                pass
        # Bounded concurrency for the expensive probe+encode (perf H4) —
        # see _GENERATE_SEM.
        with _GENERATE_SEM:
            # compute an explicit scale (avoids filtergraph comma-escaping
            # issues); one probe yields BOTH the dimensions and the
            # poster-frame seek point for videos (perf H2)
            scale = None
            seek = "1"
            if kind == "video":
                probe = _probe_video_info(full_path)
                if probe:
                    src_width, src_height, duration = probe
                    if src_width and src_height:
                        target_width = min(width, src_width) & ~1
                        if target_width >= 2 and target_width != (src_width & ~1):
                            target_height = max(2, int(src_height * target_width / src_width) & ~1)
                            scale = f"scale={target_width}:{target_height}"
                    if duration > 0.5:
                        seek = str(max(0.2, duration / 2.0))
            else:
                dimensions = _probe_wh(full_path)
                if dimensions:
                    src_width, src_height = dimensions
                    target_width = min(width, src_width) & ~1
                    if target_width >= 2 and target_width != (src_width & ~1):
                        target_height = max(2, int(src_height * target_width / src_width) & ~1)
                        scale = f"scale={target_width}:{target_height}"

            extra_args = ["-vf", scale] if scale else []
            if kind == "video":
                cmd = [FFMPEG, "-y", "-ss", seek, "-i", full_path] + extra_args + [
                    "-frames:v", "1", "-q:v", "7", thumb_path]
            else:
                cmd = [FFMPEG, "-y", "-i", full_path] + extra_args + [
                    "-frames:v", "1", "-q:v", "7", thumb_path]

            try:
                _run(cmd, timeout=20)
            except Exception:
                pass
        try:
            thumb_stats = os.stat(thumb_path)
        except OSError:
            thumb_stats = None
        if thumb_stats is not None and 0 < thumb_stats.st_size < MAX_THUMB_BYTES:
            return thumb_path
        try:
            os.remove(thumb_path)
        except OSError:
            pass
        return None
