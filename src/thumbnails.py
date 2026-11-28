"""Thumbnail / poster-frame generation via ffmpeg (optional dependency).

Everything degrades gracefully when ffmpeg / ffprobe are not on PATH:
the server simply serves the original file for images, and video tiles
fall back to the in-browser hover preview.
"""

import hashlib
import os
import shutil
import subprocess
import threading

from .config import (
    THUMB_DIR,
    MAX_THUMB_BYTES,
    ensure_cache_dirs,
)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

# per-output-file locks so two threads don't generate the same thumb twice
_thumb_locks = {}
_thumb_locks_guard = threading.Lock()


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


def generate_thumb(full_path, size, mtime, width, kind):
    """Create (or fetch from disk cache) a JPEG thumbnail.
    Returns the cache path, or None when generation is impossible."""
    if not FFMPEG:
        return None
    thumb_path = thumb_cache_path(full_path, size, mtime, width, kind)
    if os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0:
        return thumb_path
    with _thumb_lock_for(thumb_path):
        if os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0:
            return thumb_path
        if os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except OSError:
                pass

        # compute an explicit scale (avoids filtergraph comma-escaping issues)
        scale = None
        dimensions = _probe_wh(full_path)
        if dimensions:
            src_width, src_height = dimensions
            target_width = min(width, src_width) & ~1
            if target_width >= 2 and target_width != (src_width & ~1):
                target_height = max(2, int(src_height * target_width / src_width) & ~1)
                scale = f"scale={target_width}:{target_height}"

        extra_args = ["-vf", scale] if scale else []
        if kind == "video":
            seek = "1"
            if FFPROBE:
                try:
                    probe_result = subprocess.run(
                        [FFPROBE, "-v", "error", "-show_entries",
                         "format=duration", "-of", "csv=p=0", full_path],
                        stdout=subprocess.PIPE, timeout=10, check=False)
                    duration = float(probe_result.stdout.decode().strip() or 0)
                    if duration > 0.5:
                        seek = str(max(0.2, duration / 2.0))
                except Exception:
                    pass
            cmd = [FFMPEG, "-y", "-ss", seek, "-i", full_path] + extra_args + [
                "-frames:v", "1", "-q:v", "7", thumb_path]
        else:
            cmd = [FFMPEG, "-y", "-i", full_path] + extra_args + [
                "-frames:v", "1", "-q:v", "7", thumb_path]

        try:
            _run(cmd, timeout=20)
        except Exception:
            pass
        if os.path.isfile(thumb_path) and 0 < os.path.getsize(thumb_path) < MAX_THUMB_BYTES:
            return thumb_path
        try:
            os.remove(thumb_path)
        except OSError:
            pass
        return None
