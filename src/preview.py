"""Gallery Browser — composite folder-preview images (src/preview.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : One small 2x2 grid JPEG per folder tile, built & cached with ffmpeg.
Requires: Python 3.8+ (standard library only); optional: ffmpeg on PATH
          (without it composites are simply never produced)

Instead of the client loading up to four separate thumbnail images per
folder tile, the server composes the folder's up-to-four newest media
frames into a *single* 16:10 image (2x2 grid; 1x1 / 1x2 / 2+1 layouts for
fewer items) with ffmpeg, and caches it under ``cache/fpcomp/``.  Each
folder tile then costs exactly one tiny request instead of four.

The composite is a deterministic function of (folder, item list, width),
so the cache path is derived from a hash of those and needs no separate
metadata file. The final file is written atomically (build to ``.part``,
then ``os.replace``): ``/preview`` and ``composite_exists()`` read it
concurrently and must never see a half-written JPEG (a client would cache
a corrupt image for a year).

Everything degrades gracefully without ffmpeg: the composite is simply
never produced and the server falls back to passing a full-size original
through for the tile (same as the pre-composite behaviour).
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Optional

from .config import (CACHE_DIR, MAX_THUMB_BYTES, MAX_ARTIFACT_AGE_DAYS,
                     is_nonempty_file, prune_stale_artifacts)
from .thumbnails import FFMPEG, _run, generate_thumb


# ---------------------------------------------------------------------------
# 1. Global constants & configuration
# ---------------------------------------------------------------------------

# composite images live in their own cache sub-directory (perf review:
# keeps the thumbnail cache directory scannable without mixing types)
COMP_DIR: str = os.path.join(CACHE_DIR, "fpcomp")

# M3: fixed-size lock pool instead of a per-output-path dict that grew
# without bound (one Lock per unique path, never evicted). Two threads
# building the same composite still serialise on the same lock; distinct
# paths that share a slot merely serialise too — harmless, since ffmpeg
# work is already capped process-wide by the thumbnails semaphore.
_LOCK_POOL_SIZE = 64
_lock_pool: list = [threading.Lock() for _ in range(_LOCK_POOL_SIZE)]

# The composite cache directory only needs creating once per process.  It is
# touched from the request path (composite_exists() is called once per
# sub-folder tile, and again every preview-status poll), so it must stay a
# cheap no-op after first use instead of an os.makedirs() syscall per call.
_comp_dir_ready: bool = False
_comp_dir_lock: threading.Lock = threading.Lock()

# Cache hygiene (review M3): the COMP_DIR sweep runs at most once per
# _SWEEP_INTERVAL; the timestamp check is re-done under the lock so the
# warm-pool workers (up to _WARM_WORKERS_MAX of them) cannot pile up
# concurrent sweeps.
_SWEEP_INTERVAL: float = 6 * 3600.0   # seconds between COMP_DIR sweeps
_last_sweep: float = 0.0              # time.time() of the last sweep
_sweep_lock: threading.Lock = threading.Lock()


# ---------------------------------------------------------------------------
# 2. Core logic
# ---------------------------------------------------------------------------

def generate_composite(folder: str, items: list, root: str,
                       width: int) -> Optional[str]:
    """Compose up to four items into a single 16:10 JPEG tile.

    Each item first gets a small cached thumbnail (video poster frames use
    the existing mid-video seek logic), then one ffmpeg filter pass resizes
    and stacks them.  Returns the composite cache path, or None when it
    could not be produced (no ffmpeg, no decodable items, ...).
    Never raises — a failed composite must never take the browse path down
    (convention 10: graceful failure).
    """
    if not FFMPEG:
        return None
    items = list(items or [])[:4]
    if not items:
        return None
    width = max(64, int(width))
    cell_width = max(16, (width // 2) & ~1)   # 2x2 -> composite = width
    cell_height = max(16, int(cell_width * 5 / 8) & ~1)   # 16:10 overall
    out_path = get_composite_path(folder, items, width)
    if is_nonempty_file(out_path):
        return out_path
    with _get_lock_for(out_path):
        if is_nonempty_file(out_path):
            return out_path
        # Build into a temp path, then atomically rename into place.  The
        # file is only ever visible to readers in its complete form.
        part_path = out_path + ".part"
        # COMP_DIR is created once per process (_ensure_comp_dir); if it was
        # removed out-of-band (cache cleanup, manual deletion) ffmpeg cannot
        # create its .part output inside a missing directory.  Recreate it
        # here — cold path only, so the extra syscall is irrelevant — and
        # generation self-heals instead of failing until restart.
        os.makedirs(COMP_DIR, exist_ok=True)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except OSError:
                pass

        # 1) small per-item frames (cached; idempotent; per-file locked)
        thumb_paths: list = []
        for item in items:
            try:
                item_path = os.path.join(root, item["rel"].replace("/", os.sep))
                item_stats = os.stat(item_path)
            except (KeyError, TypeError, OSError):
                continue        # item vanished since the scan — skip it
            thumb = generate_thumb(
                item_path, item_stats.st_size, int(item.get("mtime") or 0),
                cell_width, item.get("kind") or "image")
            if thumb:
                thumb_paths.append(thumb)
        if not thumb_paths:
            return None
        thumb_paths = thumb_paths[:4]

        # 2) one filter pass: cover-scale each frame, stack into 2W x 2H
        count = len(thumb_paths)
        sizes = get_layout_sizes(count, cell_width, cell_height)
        inputs: list = []
        parts: list = []
        for index, (thumb_path, (tile_width, tile_height)) in enumerate(
                zip(thumb_paths, sizes)):
            inputs += ["-i", thumb_path]
            parts.append(
                "[%d:v]scale=%d:%d:force_original_aspect_ratio=increase,"
                "crop=%d:%d,setsar=1[a%d]" % (index, tile_width, tile_height,
                                              tile_width, tile_height, index))
        if count == 1:
            filt = parts[0]
        elif count == 2:
            filt = ";".join(parts) + ";[a0][a1]hstack"
        else:
            stack_layout = {3: "0_0|w0_0|0_h0",
                            4: "0_0|w0_0|0_h0|w0_h0"}[count]
            filt = ";".join(parts) + ";" + "[" + "][".join(
                "a%d" % index for index in range(count)) + "]" \
                + "xstack=inputs=%d:layout=%s" % (count, stack_layout)
        # count==1 keeps its output labelled ([a0]); ffmpeg refuses an
        # unconnected labelled pad, so it must be mapped explicitly.
        # hstack/xstack produce unlabeled pads that auto-map.
        extra_args = ["-map", "[a0]"] if count == 1 else []
        cmd = [FFMPEG, "-y"] + inputs + [
            "-filter_complex", filt] + extra_args + [
            "-frames:v", "1", "-q:v", "7",
            # explicit output format: the ".part" suffix hides the ".jpg"
            # extension, and ffmpeg can't guess the muxer from ".part"
            # alone (it aborts with "Unable to choose an output format").
            # "-update 1" pins single-image write semantics: without it the
            # image2 muxer warns "Use a pattern such as %03d ... to write a
            # single image" on every ".part" output before falling back to
            # single-image mode.
            "-f", "image2", "-update", "1", part_path]
        try:
            _run(cmd, timeout=30)
        except Exception:
            pass            # ffmpeg failed → the stat below finds nothing
        try:
            part_stats = os.stat(part_path)
        except OSError:
            part_stats = None
        if part_stats is not None and 0 < part_stats.st_size < MAX_THUMB_BYTES:
            os.replace(part_path, out_path)   # atomic: readers see either nothing or all
            return out_path
        try:
            os.remove(part_path)
        except OSError:
            pass
        return None


def composite_exists(folder: str, items: list, width) -> bool:
    """Cheap check: is this folder's composite already cached?

    One os.stat() (perf M5): this runs per sub-folder tile on every
    browse request and on every 2.5 s preview-status poll."""
    try:
        path = get_composite_path(folder, items, int(width))
        return is_nonempty_file(path)
    except Exception:
        return False


def get_composite_path(folder: str, items: list, width: int) -> str:
    """Deterministic cache path for the composite of `items` at `width`
    (same inputs always give the same file — no metadata needed)."""
    _ensure_comp_dir()
    key = "%s|%d|%s" % (
        folder,
        int(width),
        "|".join("%s:%d" % (item.get("rel"), item.get("mtime"))
                 for item in items),
    )
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return os.path.join(COMP_DIR, digest + ".jpg")


# ---------------------------------------------------------------------------
# 3. Utility functions / helpers
# ---------------------------------------------------------------------------

def _ensure_comp_dir() -> None:
    """Create the composite cache directory once per process (see the
    comment on _comp_dir_ready above)."""
    global _comp_dir_ready
    if _comp_dir_ready:
        return
    with _comp_dir_lock:
        if _comp_dir_ready:
            return
        os.makedirs(COMP_DIR, exist_ok=True)
        _comp_dir_ready = True


def sweep_composite_cache() -> None:
    """Delete orphaned composites so cache/fpcomp/ cannot grow without
    bound (review M3) — mirror of thumbnails.sweep_thumb_cache().

    The composite key embeds the folder's item list and the preview width:
    every file added/removed/edited inside a folder, and every width
    change, orphans the old composite, and nothing else removes it.  The
    warm-pool worker in httpd.py calls this after jobs; it is time-gated to
    at most one sweep per _SWEEP_INTERVAL (re-checked under the lock) and
    never raises.  A swept composite is rebuilt on the next /preview visit
    or preview-status poll, so a false positive costs one ffmpeg run."""
    global _last_sweep
    if time.time() - _last_sweep < _SWEEP_INTERVAL:
        return
    with _sweep_lock:
        # re-check under the lock: another worker may have swept already
        if time.time() - _last_sweep < _SWEEP_INTERVAL:
            return
        _last_sweep = time.time()
        prune_stale_artifacts(COMP_DIR, MAX_ARTIFACT_AGE_DAYS * 86400)


def _get_lock_for(path: str) -> threading.Lock:
    """Lock for an output path (fixed pool — M3, bounded memory)."""
    return _lock_pool[hash(path) % _LOCK_POOL_SIZE]


def get_layout_sizes(count: int, cell_width: int,
                     cell_height: int) -> list:
    """Per-input (w, h) scales so the finished canvas is always 2W x 2H.

    cell_width/cell_height is the cell size of a 2x2 layout; layouts for
    fewer items simply let some cells span the full width/height so the
    canvas never ends up with empty corners."""
    if count == 1:
        return [(2 * cell_width, 2 * cell_height)]
    if count == 2:
        return [(cell_width, 2 * cell_height)] * 2
    if count == 3:
        return [(cell_width, cell_height), (cell_width, cell_height),
                (2 * cell_width, cell_height)]
    return [(cell_width, cell_height)] * 4
