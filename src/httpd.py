"""Gallery Browser — HTTP layer (src/httpd.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : Request routing, file streaming (Range), and web UI asset serving.
Requires: Python 3.12+ (standard library only; sys.exception() is used to
          stay quiet on ordinary client-side connection aborts)

Endpoints
  GET  /                  the web UI (index.html from src/webui)
  GET  /tailwind.css      UI stylesheet (compiled Tailwind CSS; build: npm run build)
  GET  /js/core.js  etc. UI application modules (ES modules; entry point is
                         /js/app.js, which imports the rest)
  GET  /api/info          server version, root, ffmpeg availability
  GET  /api/config        full config incl. user settings
  POST /api/config        change root_dir and/or user settings
  GET  /api/browse        one folder's entries (dirs + media)
  GET  /api/gallery       a page of the full media set (server-side sorted)
  POST /api/durations     video lengths for a batch of rel paths (probe-on-demand)
  GET  /thumb             cached thumbnail (503 while the background warm
                          pass still generates it) or pass-through original
  GET  /preview           one composite folder-preview image (browse tiles;
                          503 while the warm pool still generates it)
  GET  /api/preview-status  generation status of a folder's child previews
  GET  /file              the full file, with HTTP Range support
"""

from __future__ import annotations

import gzip
import ipaddress
import json
import mimetypes
import os
import queue
import re
import sys
import threading
import time
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .config import (
    CACHE_DIR,
    VERSION,
    WEBUI_DIR,
    MIME_BY_EXT,
    ensure_cache_dirs,
    get_config,
    classify_kind,
    merge_settings,
    is_nonempty_file,
    get_real_root,
    safe_resolve,
    save_config,
    set_root,
)
from .ctime import creation_time
from .durations import BATCH_MAX, ensure_durations, get_many
from .log import log_error, log_warn
from .preview import (COMP_DIR, composite_exists, get_composite_path,
                      generate_composite, sweep_composite_cache)
from .scan import clear_scan_cache, get_gallery
from .thumbnails import FFMPEG, enqueue_thumb_priority, get_thumb_cache_path


# ---------------------------------------------------------------------------
# 1. Global constants & shared state
# ---------------------------------------------------------------------------

# folder content previews (browse-mode tiles):
# The (folder -> up to 4 newest media) list is computed once and cached in
# cache/folder_previews.json, keyed by the folder's own mtime — adding,
# removing or renaming an entry inside the folder bumps that mtime and
# invalidates the entry automatically. When a folder is first seen, a
# background thread builds the folder's *composite* preview image (a single
# 16:10 JPEG containing up to 4 frames, see preview.py), so each tile costs
# the client exactly one tiny request and the browse response itself never
# blocks on generation.
_PREVIEW_CACHE_PATH: str = os.path.join(CACHE_DIR, "folder_previews.json")
_preview_lock: threading.Lock = threading.Lock()
_preview_cache: "OrderedDict" = OrderedDict()  # folder path -> {"mtime": int, "items": [...], "warmed": bool}
_warming: set = set()  # folders queued or in-flight in the warm-up pool
# Folders whose composite build was actually attempted and failed, mapped
# to the folder's mtime at failure time.  This map — and only this map —
# backs the terminal "failed" status in /api/preview-status (H1 fix: a
# folder that is merely *not built yet* reports "warming", never "failed",
# so the client can no longer latch a transient state as permanent).
# The mark is sticky: a failed folder is NOT re-enqueued while its content
# is unchanged (that would oscillate warming→failed forever for a folder
# whose build can never succeed); when files are added/removed inside it
# (mtime change) the mark lifts and the next visit retries the build.
_preview_failed: dict = {}

# Debounced persistence of the preview list.
#
# get_current_items() runs once per sub-folder tile, so a folder with many
# children means hundreds of calls per single browse request.  The old code
# re-wrote the whole (growing) JSON cache on *every* one of those calls — an
# O(n^2) burst of disk I/O that ran synchronously in the request the UI was
# waiting on, and was the dominant cost of opening a folder with many
# sub-folders.  Now the request path only updates the in-memory dict and
# flags it dirty; one daemon saver thread flushes to disk at most once per
# _PREVIEW_SAVE_INTERVAL seconds, coalescing a whole request's updates into a
# single write.  Because the cache is an optimization (the composites it
# references are already on disk), a skipped/lost flush is harmless.
_PREVIEW_SAVE_INTERVAL: float = 1.0
_preview_dirty: bool = False
_preview_dirty_lock: threading.Lock = threading.Lock()
_preview_saver_started: bool = False

# composite warm-up pool: a fixed worker count drains the job queue (see
# the pool comment below for the concurrency rationale). A second, smaller
# LIFO stack holds the composites for the folder tiles the client is
# actually showing (the preview-status poll reports them via `vis=`); a
# DEDICATED priority worker drains it (CR-001) — newest first, so the
# folder the user navigated to last fills in before an older folder's
# leftovers (recency beats stale visibility signals; same reasoning as the
# thumb priority stack in thumbnails.py).
_warm_queue: "queue.Queue" = queue.Queue()
_comp_prio_queue: "queue.LifoQueue" = queue.LifoQueue()
_warm_pool: list = []
_warm_pool_lock: threading.Lock = threading.Lock()
_WARM_WORKERS_MAX: int = 8
# CR-001: the priority stack is drained by a dedicated worker spawned on
# demand (thumbnails.py's thumb-prio pattern), never by the warm-pool
# workers — those park on _warm_queue.get() and would never see priority
# jobs enqueued after the normal queue drained (the common steady state).
_comp_prio_running: bool = False   # True while the priority drain worker is alive
_comp_prio_lock: threading.Lock = threading.Lock()  # guards the flag; makes retire atomic

# /api/browse response cache (perf review M4):
# Every /api/browse request used to re-stat each entry and call
# creation_time() (a ctypes statx per media file) — re-opening a folder
# repeated the whole syscall burst. The response is now cached per
# (folder, folder-mtime), exactly like get_current_items() does for previews
# (same invalidation semantics: any add/remove/rename inside the folder
# bumps its mtime and invalidates the entry). Re-visits are O(1).
# LRU-bounded at 1024 folders.
_BROWSE_CACHE_MAX: int = 1024
_browse_cache: "OrderedDict" = OrderedDict()  # folder path -> {"mtime": int, "entries": list}
_browse_cache_lock: threading.Lock = threading.Lock()

# connection-level failures: safe to swallow in routing wrappers — the
# client is already gone, so there is no response left to send.
_CONN_ERRORS = (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)

# web UI assets: fixed names only (no user-controlled paths). The UI code
# is split into ES modules under webui/js/ (entry: app.js, which imports
# the rest by relative path), so each module gets its own fixed route.
WEBUI_ASSETS: dict = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/tailwind.css": ("tailwind.css", "text/css; charset=utf-8"),
    "/js/core.js": ("js/core.js", "text/javascript; charset=utf-8"),
    "/js/media.js": ("js/media.js", "text/javascript; charset=utf-8"),
    "/js/cards.js": ("js/cards.js", "text/javascript; charset=utf-8"),
    "/js/browse.js": ("js/browse.js", "text/javascript; charset=utf-8"),
    "/js/lightbox.js": ("js/lightbox.js", "text/javascript; charset=utf-8"),
    "/js/app.js": ("js/app.js", "text/javascript; charset=utf-8"),
}


# ---------------------------------------------------------------------------
# 2. Preview-list cache (in-memory + debounced on-disk)
# ---------------------------------------------------------------------------

def _load_preview_cache() -> None:
    """Load the persisted preview list (optimization only; a corrupt or
    missing file simply means an empty cache)."""
    global _preview_cache
    try:
        with open(_PREVIEW_CACHE_PATH, "r", encoding="utf-8") as cache_file:
            data = json.load(cache_file)
        if isinstance(data, dict):
            _preview_cache = OrderedDict((folder, entry)
                                         for folder, entry in data.items()
                                         if isinstance(entry, dict)
                                         and isinstance(entry.get("items"), list))
    except Exception:
        _preview_cache = OrderedDict()


def _save_preview_cache() -> None:
    """Persist the in-memory preview list (optimization only).

    Takes a snapshot under _preview_lock and writes it outside the lock, so
    it never blocks the request path on I/O and never iterates a dict while
    another thread mutates it.  The file is only read back on next start; the
    composites it points at live in cache/fpcomp/ regardless."""
    try:
        ensure_cache_dirs()
        with _preview_lock:
            data = dict(_preview_cache)
        with open(_PREVIEW_CACHE_PATH, "w", encoding="utf-8") as cache_file:
            # compact separators (perf M6): ~9 % smaller file, ~10 % faster
            json.dump(data, cache_file, separators=(",", ":"))
    except Exception:
        pass  # the cache is an optimization only


def _mark_preview_dirty() -> None:
    """Flag the preview cache for persistence and lazily start the saver.
    Never blocks on I/O — safe to call from the request path and workers."""
    global _preview_dirty, _preview_saver_started
    with _preview_dirty_lock:
        _preview_dirty = True
        if _preview_saver_started:
            return
        _preview_saver_started = True
    threading.Thread(target=_preview_saver_loop, name="preview-save",
                     daemon=True).start()


def _preview_saver_loop() -> None:
    """Singleton daemon: persist the preview cache at most once per interval
    whenever it is dirty."""
    global _preview_dirty
    while True:
        time.sleep(_PREVIEW_SAVE_INTERVAL)
        with _preview_dirty_lock:
            if not _preview_dirty:
                continue
            _preview_dirty = False
        _save_preview_cache()


def list_folder_media(folder_path: str, root: str, limit: int) -> list:
    """Up to `limit` most recently modified media files directly inside
    `folder_path` (non-recursive; [] on any I/O error)."""
    items: list = []
    try:
        with os.scandir(folder_path) as scandir_iter:
            for entry in scandir_iter:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    kind = classify_kind(entry.name)
                    if kind not in ("image", "video"):
                        continue
                    file_stats = entry.stat(follow_symlinks=False)
                    rel_path = os.path.relpath(entry.path, root).replace(os.sep, "/")
                    items.append({"rel": rel_path, "kind": kind,
                                  "mtime": int(file_stats.st_mtime)})
                except OSError:
                    continue
    except OSError:
        return []
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items[:limit]


def get_current_items(full: str, root: str, limit: int = 4) -> list:
    """Preview list for `full`, mtime-aware: recomputed when the folder's
    mtime changed (files added/removed/renamed).  No warm-up side effects;
    safe to call from read-only endpoints.

    The (expensive: scandir + per-file stat) walk runs OUTSIDE
    _preview_lock — it happens on warm-pool worker threads (discovery
    jobs), and a walking worker must never block request threads that
    only read the cache."""
    try:
        folder_mtime = int(os.stat(full).st_mtime)
    except OSError:
        return []
    with _preview_lock:
        cache_entry = _preview_cache.get(full)
        if cache_entry is not None and cache_entry.get("mtime") == folder_mtime:
            _preview_cache.move_to_end(full)   # LRU touch (perf M2)
            return list(cache_entry.get("items") or [])
    items = list_folder_media(full, root, limit)   # walk outside the lock
    with _preview_lock:
        cache_entry = _preview_cache.get(full)
        if cache_entry is None or cache_entry.get("mtime") != folder_mtime:
            _preview_cache[full] = {"mtime": folder_mtime, "items": items,
                                    "warmed": False}
            while len(_preview_cache) > 1024:  # LRU-evict the single oldest
                # (perf M2) — the old clear() re-computed *every* folder
                # preview on the next browse after the cap was crossed
                _preview_cache.popitem(last=False)
            _mark_preview_dirty()   # debounced — coalesced, not per-folder
    return items


def _cached_items(full: str):
    """(items, known) from the preview cache — no walk, no side effects.
    known=False means the folder's item list has not been computed for its
    current mtime yet (first sighting, mtime change, or LRU eviction)."""
    try:
        folder_mtime = int(os.stat(full).st_mtime)
    except OSError:
        return None, False
    with _preview_lock:
        cache_entry = _preview_cache.get(full)
        if cache_entry is not None and cache_entry.get("mtime") == folder_mtime:
            _preview_cache.move_to_end(full)
            return list(cache_entry.get("items") or []), True
    return None, False


def _reset_preview_state() -> None:
    """Drop all in-memory preview state after a runtime root change.

    The cache is keyed by *absolute* folder paths, so old-root entries can't
    collide with the new root — but they'd just linger (memory + the on-disk
    folder_previews.json + stale composites) until the LRU cap evicts them.
    In-flight warm jobs are drained; any that already ran are harmless
    (idempotent builders, keys that no longer match live requests).
    """
    global _preview_cache
    with _preview_lock:
        _preview_cache = OrderedDict()
        _warming.clear()
        _preview_failed.clear()
    with _browse_cache_lock:
        _browse_cache.clear()
    while True:   # discard queued-but-unstarted warm jobs
        try:
            _warm_queue.get_nowait()
        except queue.Empty:
            break
    with _comp_prio_lock:   # CR-001: drain under the worker's retire lock so
        while True:         # its empty()→get_nowait() cannot race this drain
            try:
                _comp_prio_queue.get_nowait()
            except queue.Empty:
                break
    try:
        os.remove(_PREVIEW_CACHE_PATH)
    except OSError:
        pass
    try:
        for name in os.listdir(COMP_DIR):
            try:
                os.remove(os.path.join(COMP_DIR, name))
            except OSError:
                pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 3. Composite warm-up pool
# ---------------------------------------------------------------------------

def _run_composite_job(job) -> None:
    """Build one queued composite and settle its bookkeeping.  Shared by the
    warm-pool workers and the priority drain worker (CR-001).  `items` may
    be None — a DISCOVERY job: the walk happens here, off the request path.
    generate_composite() is idempotent and per-output locked, so it is safe
    to run alongside on-demand /preview requests for the same folder."""
    build_ok = None            # None = nothing to build (empty folder) — NOT "raised" (CR-003)
    job_folder_mtime = -1
    try:
        # Unpack inside the try: a malformed job must raise, not kill
        # the worker (the pool never heals) and strand the folder in
        # _warming forever.
        full, root, items = job
        if items is None:
            # discovery job: walk the folder here (in the background)
            # and persist the item list for later fast paths
            items = get_current_items(full, root, 4)
        if items:
            # The composite is displayed in a ~190-250 CSS px card; the
            # preview_width default (480 px) keeps it sharp on retina
            # screens while staying a few KB even for big originals.
            width = int(get_config()["preview_width"])
            build_ok = generate_composite(full, items, root, width) is not None
    except Exception:
        # CR-003: a raised build is a failed build — mark the folder
        # terminal-failed (mtime-gated) as pre-branch code did. None
        # stays reserved for "nothing to build" (empty item list).
        build_ok = False
    finally:
        if isinstance(job, (tuple, list)) and job:
            job_folder = job[0]
            with _preview_lock:
                _warming.discard(job_folder)
                # H1: only a genuinely failed build marks the folder
                # terminal-failed; a success clears any stale mark and
                # an empty folder (build_ok None) is simply "nothing to
                # preview".
                if build_ok:
                    _preview_failed.pop(job_folder, None)
                elif build_ok is False:
                    try:
                        job_folder_mtime = int(os.stat(job_folder).st_mtime)
                    except OSError:
                        job_folder_mtime = -1
                    _preview_failed[job_folder] = job_folder_mtime
                cache_entry = _preview_cache.get(job_folder)
                if cache_entry:
                    cache_entry["warmed"] = True
        _mark_preview_dirty()


def _warm_worker() -> None:
    """One pool worker: drain the normal job queue and build each composite.
    CR-001: priority jobs go to the dedicated _comp_prio_worker — polling
    both queues here starved them whenever the normal queue ran dry and
    every worker parked on the blocking get()."""
    while True:
        job = _warm_queue.get()
        if job is None:            # shutdown sentinel (reserved)
            _warm_queue.task_done()
            break
        try:
            _run_composite_job(job)
        finally:
            _warm_queue.task_done()
        # M3: prune orphaned composites — rate-gated (~free unless a sweep
        # is due) and on this background worker, never on a request thread
        sweep_composite_cache()


def _comp_prio_worker() -> None:
    """CR-001: drain the visible-folder priority stack until empty, then
    retire (the next priority enqueue starts a fresh worker).  Retiring
    sets the flag in the SAME lock hold as the empty observation: a job
    appended after the observation always finds the flag cleared and
    spawns a new worker — no stranded job (the CR-002 pattern, applied
    here too)."""
    global _comp_prio_running
    try:
        while True:
            with _comp_prio_lock:
                if _comp_prio_queue.empty():
                    _comp_prio_running = False
                    return
                job = _comp_prio_queue.get_nowait()
            try:
                _run_composite_job(job)
            finally:
                _comp_prio_queue.task_done()
            # M3: prune orphaned composites (rate-gated, background thread)
            sweep_composite_cache()
    finally:
        with _comp_prio_lock:
            # safety net for unexpected exits; a dead worker with a
            # non-empty queue self-heals on the next enqueue via
            # _ensure_comp_prio_worker()
            _comp_prio_running = False


def _ensure_comp_prio_worker() -> None:
    """CR-001: spawn the priority drain worker if none is running.  Call
    AFTER putting the job — the put must be visible before the flag check,
    and the worker retires under the same lock the check takes."""
    global _comp_prio_running
    with _comp_prio_lock:
        if not _comp_prio_running:
            _comp_prio_running = True
            threading.Thread(target=_comp_prio_worker, daemon=True,
                             name="preview-prio").start()


def _ensure_warm_pool() -> None:
    """Start the fixed-size composite warm-up pool (once, lazily).

    Concurrency is bounded to ~the CPU count (capped) so a folder with many
    children can't start hundreds of ffmpeg builds at once — the old
    one-thread-per-folder design saturated CPU/disk and made previews take a
    very long time to finish.  Enqueueing work (below) is always cheap; the
    pool drains it in the background.
    """
    global _warm_pool
    with _warm_pool_lock:
        if _warm_pool:
            return
        worker_count = max(2, min(_WARM_WORKERS_MAX, os.cpu_count() or 2))
        _warm_pool = [threading.Thread(target=_warm_worker,
                                       name="preview-warm-%d" % worker_index,
                                       daemon=True)
                      for worker_index in range(worker_count)]
        for worker in _warm_pool:
            worker.start()


def get_folder_preview(full: str, root: str, limit: int = 4,
                       priority: bool = False):
    """Cached preview list for a Browse tile, or None when unknown.

    Never walks the folder on the request path: a folder whose item list is
    not in the cache yet gets a background DISCOVERY job (the warm pool
    walks it and builds its composite); /api/preview answers 503 until then
    and the client's preview-status poll settles the tile.  Repeat visits
    are served from the cache.  Without ffmpeg there is no composite pool
    to discover with and /preview needs the item list for its pass-through
    fallback, so that one case still walks (one folder per request;
    request threads run concurrently)."""
    if not FFMPEG:
        return get_current_items(full, root, limit)
    items, known = _cached_items(full)
    spawn = False
    with _preview_lock:
        if known:
            # Warm unless this folder's composite already exists for the
            # *current* preview width.  Checking the actual cache file
            # (rather than only the flag in folder_previews.json)
            # self-heals old cache formats from before composites existed
            # and re-warms after a preview_width change or a cleared
            # cache/ directory.
            preview_width = int(get_config()["preview_width"])
            if (items and full not in _warming
                    and not composite_exists(full, items, preview_width)):
                # H1: a previously failed build stays terminal while the
                # folder's content is unchanged — only an mtime change
                # (files added, removed or renamed inside) lifts the mark
                # and retries.
                failed_at = _preview_failed.get(full)
                if failed_at is not None:
                    try:
                        now_mtime = int(os.stat(full).st_mtime)
                    except OSError:
                        now_mtime = -1
                    if now_mtime == failed_at:
                        return items      # terminal — do not re-enqueue
                    del _preview_failed[full]   # content changed → retry
                _warming.add(full)
                spawn = True
        elif full not in _warming:
            # unknown item list: queue a discovery job (walk + composite);
            # the same terminal gate keeps a doomed folder from spinning
            failed_at = _preview_failed.get(full)
            if failed_at is not None:
                try:
                    now_mtime = int(os.stat(full).st_mtime)
                except OSError:
                    now_mtime = -1
                if now_mtime == failed_at:
                    return None           # terminal — stays queued-out
                del _preview_failed[full]  # content changed → retry
            _warming.add(full)
            spawn = True
    if spawn:
        if priority:
            # CR-001: put BEFORE the flag check — the worker's empty-stack
            # observation and flag clear are one lock hold, so a job put
            # here is either seen by a running worker or triggers a fresh
            # spawn.  Priority jobs do not need the warm pool at all.
            _comp_prio_queue.put((full, root, items))   # items None = discovery
            _ensure_comp_prio_worker()
        else:
            _ensure_warm_pool()
            _warm_queue.put((full, root, items))
    return items


# load the persisted preview list once at import (see _load_preview_cache)
_load_preview_cache()


# ---------------------------------------------------------------------------
# 4. Small shared helpers
# ---------------------------------------------------------------------------

def get_image_ctype(path: str, default: str = "image/jpeg") -> str:
    """A real MIME type for an image file, by extension (with a
    mimetypes fallback). Used for originals served un-downscaled."""
    ext = os.path.splitext(path)[1].lower()
    return (MIME_BY_EXT.get(ext)
            or mimetypes.guess_type(path)[0]
            or default)


# ---------------------------------------------------------------------------
# 5. HTTP handler
# ---------------------------------------------------------------------------

# M4: Range-header parsing for serve_file().  RFC 9110 lets a server ignore
# a Range header it does not understand (→ full 200) or answer an
# unsatisfiable one with 416; multi-range requests get a proper
# multipart/byteranges 206 instead of silently degrading to 200.
_RANGE_UNIT_RE = re.compile(r"^\s*bytes\s*=\s*(.*)$", re.IGNORECASE)
_RANGE_SPEC_RE = re.compile(r"^\s*(\d*)-(\d*)\s*$")


def _parse_range_header(header, size):
    """Parse a Range header into a list of inclusive (start, end) spans.

    Returns None when the header must be ignored (absent, not a ``bytes=``
    unit, empty/malformed spec list, or every spec syntactically invalid —
    RFC 9110 §14.1.1: a server that cannot parse the header may ignore it
    and serve the full representation).  Returns an empty list when the
    header parsed but no spec is satisfiable (→ 416).  Overlapping specs
    are served as given (servers MAY coalesce; we do not).
    """
    if not header:
        return None
    unit_match = _RANGE_UNIT_RE.match(header)
    if not unit_match:
        return None
    specs = [part for part in unit_match.group(1).split(",") if part.strip()]
    if not specs:
        return None
    if size <= 0:
        # an empty file has no satisfiable byte range
        return [] if any(_RANGE_SPEC_RE.match(part) for part in specs) else None
    spans = []
    parsed = 0
    for part in specs:
        spec_match = _RANGE_SPEC_RE.match(part)
        if not spec_match:
            continue
        parsed += 1
        first_text, last_text = spec_match.group(1), spec_match.group(2)
        if first_text == "" and last_text == "":
            continue                            # "bytes=-" is not a range
        if first_text == "":
            # suffix range: the last N bytes
            n = int(last_text)
            if n <= 0:
                # a 0-byte suffix range can never be satisfiable — drop the
                # spec. It was already counted in `parsed` above, so a
                # request whose specs are all unsatisfiable still answers
                # 416 rather than being ignored with a full 200.
                continue
            start = max(0, size - n)
            end = size - 1
        elif last_text == "":
            start = int(first_text)
            end = size - 1
        else:
            start = int(first_text)
            end = min(int(last_text), size - 1)
        if start > end or start >= size:
            continue                            # unsatisfiable spec — drop it
        spans.append((start, end))
    if not spans:
        # nothing satisfiable: 416 when at least one spec was well-formed
        # (the client asked for bytes that cannot exist), ignore → full 200
        # when the header was garbage (RFC 9110 permits ignoring it)
        return [] if parsed else None
    return spans


def _multipart_boundary():
    """Random-per-response boundary for multipart/byteranges bodies (M4)."""
    return uuid.uuid4().hex


class Handler(BaseHTTPRequestHandler):
    """Handler: REQUEST HANDLER — one instance per client connection.

    Routes GET/POST requests to the endpoint methods below, streams files
    (with HTTP Range for video seeking), and serves the fixed web UI
    assets.  HTTP/1.1 keep-alive with a 60 s idle timeout so dead clients
    don't pin handler threads.

    Methods (routing): do_GET, do_POST, route_get
    Methods (endpoints): api_webui, api_config_get, api_config_post,
    api_durations, api_browse, api_gallery, api_thumb,
    api_preview, api_preview_status, api_file
    Methods (helpers): send_response_body, send_error_json,
    read_json_body, serve_file
    """

    protocol_version = "HTTP/1.1"
    server_version = "GalleryBrowser/" + VERSION
    # Idle keep-alive connections used to pin a handler thread forever
    # (one thread per connection). BaseHTTPRequestHandler applies this as
    # the socket timeout, so dead/idle clients are reaped after 60 s of
    # silence (perf L1). Only matters with many tabs/clients.
    timeout = 60

    # -- helpers ------------------------------------------------------------

    def log_message(self, fmt, *args):  # keep stderr quiet except on errors
        if " 4" in str(args) or " 5" in str(args):
            log_warn("[HTTP] %s - %s" % (self.address_string(), fmt % args))

    def send_response_body(self, code, body=b"",
                           content_type="application/json; charset=utf-8",
                           extra_headers=None):
        """Send a full response (headers + optional body) and, when the
        JSON/HTML body is large, gzip it for clients that accept it
        (perf L3): a 300-entry gallery page is ~40-60 KB of JSON, and the
        ~ms compression cost beats the transfer on LAN/remote use."""
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        gzipped = False
        if (len(body) >= 1024
                and (content_type.startswith("application/json")
                     or content_type.startswith("text/html"))
                and "gzip" in (self.headers.get("Accept-Encoding") or "")):
            try:
                body = gzip.compress(body)
                gzipped = True
            except Exception:
                pass
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Announce the close when the server is going to drop the connection
        # anyway (unread request body, mid-stream failure): the client must
        # not reuse the socket, and HTTP/1.1 is keep-alive by default.
        if self.close_connection:
            self.send_header("Connection", "close")
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        # Only add the default when extra_headers doesn't already set
        # Cache-Control: two contradictory headers (e.g. no-store + public)
        # would combine per RFC 9110 and no-store would silently defeat the
        # cache.
        if not extra_headers or "Cache-Control" not in extra_headers:
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for header_name, header_value in extra_headers.items():
                self.send_header(header_name, header_value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def send_error_json(self, code, msg):
        """Uniform JSON error body (convention 12: consistent user-facing
        error format)."""
        self.send_response_body(code, {"error": msg})

    def read_json_body(self):
        """Parse the request body as a JSON value, or None on any problem
        (the caller then answers 400)."""
        try:
            content_length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return None          # malformed Content-Length → caller sends 400
        if content_length <= 0:
            return {}
        if content_length > (1 << 20):
            # Don't parse bodies this large — and don't leave them unread on
            # the socket either: leftover body bytes would be parsed as the
            # next request on the keep-alive connection and desync it.
            self.close_connection = True
            return None
        raw = self.rfile.read(content_length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _host_is_local(self) -> bool:
        """True when the request's Host header addresses the server by IP
        literal or the name "localhost" (review finding H1).

        A DNS-rebinding attack points an attacker-registered hostname
        (evil.com) at the victim's loopback adapter: the browser then
        sends Host: evil.com while the TCP connection still reaches this
        server, and same-origin policy no longer protects the data.
        Rejecting every Host that is not a bare IP or "localhost" breaks
        the attack — an attacker page can never make the browser emit
        such a Host header unless the page itself was served from one,
        in which case it is same-origin anyway.  Hostnames are rejected
        on purpose: they are exactly what rebinding controls.  LAN access
        via http://192.168.x.y:port keeps working — an IP literal is not
        rebindable.
        """
        hostport = (self.headers.get("Host") or "").strip()
        if not hostport:
            return False                      # HTTP/1.1 requires a Host
        if hostport.startswith("["):          # [::1] or [::1]:port
            end = hostport.find("]")
            if end < 0:
                return False
            host, rest = hostport[1:end], hostport[end + 1:]
            if rest and not (rest[0] == ":" and rest[1:].isdigit()):
                return False
        else:                                 # name or IPv4[:port]
            host, sep, port = hostport.partition(":")
            if sep and not port.isdigit():
                return False
        if host.lower() == "localhost":
            return True
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return True

    def _origin_is_own(self) -> bool:
        """True when the Origin header is absent or equals this server's
        own origin (review finding H1) — the CSRF gate for POST.

        Browsers attach Origin to every cross-origin request AND to every
        same-origin POST, so a foreign Origin means another site's script
        initiated the request.  That matters because POST /api/config can
        be sent as a CORS "simple request" (Content-Type: text/plain),
        which needs no preflight — without this check any page the user
        visits could re-point root_dir.  Non-browser clients (curl,
        scripts) send no Origin and pass: they are the operator.
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin == "http://" + (self.headers.get("Host") or "").strip()

    # -- routing ------------------------------------------------------------

    def do_GET(self):
        """Dispatch one GET request; connection-level failures are the
        client's (already-gone socket) and are swallowed."""
        try:
            self.route_get()
        except _CONN_ERRORS:
            self.close_connection = True
        except Exception as exc:
            # Log the detail server-side; don't echo it to the client.
            log_error("[HTTP] unhandled error: %r" % (exc,))
            self.close_connection = True   # headers may be half-sent
            try:
                self.send_error_json(500, "internal error")
            except Exception:
                pass

    def do_POST(self):
        """Dispatch one POST request (/api/config, /api/durations)."""
        try:
            if not self._host_is_local() or not self._origin_is_own():
                # H1 gate: a rebound hostname or a foreign Origin means
                # this request was crafted by another site's script.  The
                # body may still be in flight, so the connection must not
                # be reused (same rule as the 404 path below).
                self.close_connection = True
                self.send_error_json(403, "forbidden")
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api/config":
                self.api_config_post()
                return
            if parsed.path == "/api/durations":
                self.api_durations()
                return
            # The request body (if any) is left unread, so the connection
            # must not be reused: the leftover bytes would be parsed as the
            # next request and desync the keep-alive stream.
            self.close_connection = True
            self.send_error_json(404, "not found")
        except _CONN_ERRORS:
            self.close_connection = True
        except Exception as exc:
            # Log the detail server-side; don't echo it to the client.
            log_error("[HTTP] unhandled error: %r" % (exc,))
            self.close_connection = True   # headers may be half-sent
            try:
                self.send_error_json(500, "internal error")
            except Exception:
                pass

    def route_get(self):
        """Route one GET request to the matching endpoint by URL path."""
        if not self._host_is_local():
            # H1 gate: a Host header that is not an IP literal / localhost
            # means the request arrived via a DNS-rebound hostname — the
            # browser was pointed here by another site's script.
            self.send_error_json(403, "forbidden")
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = (query.get("path") or [""])[0]
        url_path = parsed.path

        if url_path in WEBUI_ASSETS:
            self.api_webui(url_path)
            return

        if url_path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if url_path == "/api/info":
            config = get_config()
            self.send_response_body(200, {
                "version": VERSION,
                "root_dir": config["root_dir"],
                "ffmpeg": bool(FFMPEG),
                "thumb_width": int(config["thumb_width"]),
                "preview_width": int(config["preview_width"]),
                "settings": config["settings"],
            })
            return

        if url_path == "/api/config":
            self.api_config_get()
            return

        if url_path == "/api/browse":
            self.api_browse(path)
            return

        if url_path == "/api/gallery":
            filter_text = (query.get("filter") or [""])[0].strip()
            try:
                offset = int((query.get("offset") or ["0"])[0])
                limit = int((query.get("limit") or ["300"])[0])
            except (TypeError, ValueError):
                self.send_error_json(400, "offset and limit must be integers")
                return
            sort = (query.get("sort") or ["name"])[0]
            kind = (query.get("kind") or ["all"])[0]
            if kind not in ("all", "image", "video"):
                kind = "all"
            try:
                direction = int((query.get("dir") or ["1"])[0])
            except (TypeError, ValueError):
                direction = 1
            try:
                entries, total = get_gallery(
                    get_real_root(), filter_text, offset, limit, sort,
                    direction, kind)
            except Exception as exc:
                log_error("[GALLERY] scan failed: %r" % (exc,))
                self.send_error_json(500, "gallery scan failed")
                return
            self.send_response_body(200, {"entries": entries, "total": total})
            return

        if url_path == "/thumb":
            self.api_thumb(path, query)
            return

        if url_path == "/preview":
            self.api_preview(path)
            return

        if url_path == "/api/preview-status":
            self.api_preview_status(path, query)
            return

        if url_path == "/file":
            self.api_file(path)
            return

        self.send_error_json(404, "not found")

    # -- endpoints ------------------------------------------------------------

    def api_webui(self, url_path):
        """Serve one of the fixed web UI assets from src/webui.

        Fixed assets used to go out with the default no-store and no ETag,
        so every full page load re-downloaded and re-parsed ~115 KB of
        CSS/JS (perf H5). A 24 h max-age was tried first, but it made every
        update invisible until a hard reload: a stale client module served
        from the browser cache kept talking to the new server (e.g. the old
        cards.js keyed folder tiles off a browse field the new server no
        longer sent, and dropped video posters on the first 503). The bundle
        is therefore revalidated on every navigation: ETag + no-cache means
        a bodyless 304 (~200 bytes) when unchanged — still far cheaper than
        re-downloading the bundle — and an update lands on the very next
        normal page load with no hard reload.
        """
        name, content_type = WEBUI_ASSETS[url_path]
        asset_path = os.path.realpath(os.path.join(WEBUI_DIR, name))
        if not asset_path.startswith(os.path.realpath(WEBUI_DIR) + os.sep) \
                or not os.path.isfile(asset_path):
            self.send_error_json(404, "web asset missing (incomplete install?)")
            return
        try:
            asset_stats = os.stat(asset_path)
        except OSError:
            self.send_error_json(404, "web asset missing (incomplete install?)")
            return
        etag = '"%x-%x"' % (asset_stats.st_mtime_ns, asset_stats.st_size)
        if_none_match = self.headers.get("If-None-Match")
        if if_none_match and (if_none_match.strip() == "*" or etag in if_none_match):
            # 304 WITHOUT reading the body (perf M4): the ETag is derived
            # from the stat alone, so a revalidation costs one stat + a few
            # headers instead of a full read of the bundle — and revalidation
            # happens on every navigation by design (see above).
            self.send_response(304)
            self.send_header("ETag", etag)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            return
        try:
            with open(asset_path, "rb") as asset_file:
                body = asset_file.read()
        except OSError:
            self.send_error_json(404, "web asset missing (incomplete install?)")
            return
        self.send_response_body(200, body, content_type,
                   extra_headers={"ETag": etag,
                                  "Cache-Control": "no-cache"})

    def api_config_get(self):
        """Current configuration, including user settings."""
        config = get_config()
        self.send_response_body(200, {key: config[key]
                         for key in ("root_dir", "host", "port",
                                     "thumb_width", "preview_width",
                                     "scan_ttl", "image_downscale",
                                     "settings")})

    def api_config_post(self):
        """Update root_dir and/or user settings; persist to config.json."""
        data = self.read_json_body()
        if data is None:
            self.send_error_json(400, "invalid JSON")
            return
        if not isinstance(data, dict):
            self.send_error_json(400, "body must be a JSON object")
            return
        changed = False

        root = (data.get("root_dir") or "").strip()
        if root:
            if not os.path.isdir(root):
                self.send_error_json(400, "directory does not exist")
                return
            set_root(root)
            clear_scan_cache()
            _reset_preview_state()
            changed = True

        settings_patch = data.get("settings")
        if isinstance(settings_patch, dict):
            merge_settings(settings_patch)
            changed = True

        if not changed:
            self.send_error_json(400, "nothing to update (send root_dir and/or settings)")
            return
        save_config()
        config = get_config()
        self.send_response_body(200, {"ok": True, "root_dir": config["root_dir"],
                         "settings": config["settings"]})

    def api_durations(self):
        """Video lengths for a batch of files the client is about to show.

        The client posts the rel paths of the videos on the cards it
        renders; fresh rows in the durations DB answer instantly, missing
        or stale ones are probed (in parallel, under the shared ffmpeg
        semaphore) and checkpointed to cache/durations.db.  Every rel goes
        through the same safe_resolve escape-hatch check as the file
        endpoints, and the mtime is re-stat'ed server-side so a client
        cannot poison the cache with a wrong stamp.  The batch is capped
        (durations.BATCH_MAX) so one request cannot monopolise ffprobe."""
        data = self.read_json_body()
        if data is None:
            self.send_error_json(400, "invalid JSON")
            return
        if not isinstance(data, dict):
            self.send_error_json(400, "body must be a JSON object")
            return
        items = data.get("items")
        if not isinstance(items, list):
            self.send_error_json(400, "items must be a list of rel paths")
            return
        pairs = []
        seen = set()
        for rel in items[:BATCH_MAX]:
            if not isinstance(rel, str) or not rel or rel in seen:
                continue
            seen.add(rel)
            full, rel_clean = safe_resolve(rel)
            if full is None or not os.path.isfile(full):
                continue        # outside root / vanished — simply unknown
            try:
                file_stats = os.stat(full)
            except OSError:
                continue
            pairs.append((rel_clean, full, int(file_stats.st_mtime)))
        self.send_response_body(200, {"durations": ensure_durations(pairs)})

    def api_browse(self, rel):
        """One folder's entries (dirs + media).

        Sub-folder preview lists are deliberately NOT computed here: the
        walk per sub-folder (scandir + per-file stat) used to run
        synchronously for every directory entry, which made opening a
        folder with many sub-folders take seconds.  Item lists are
        discovered by the warm pool in the background (get_folder_preview
        queues discovery jobs); folder tiles settle via /api/preview-status
        instead of waiting on this request."""
        full, rel_clean = safe_resolve(rel)
        if full is None or not os.path.isdir(full):
            self.send_error_json(404, "directory not found (or outside root)")
            return
        root = get_real_root()
        try:
            folder_mtime = int(os.stat(full).st_mtime)
        except OSError:
            self.send_error_json(404, "directory not found (or outside root)")
            return
        entries = None
        with _browse_cache_lock:
            cached = _browse_cache.get(full)
            if cached is not None and cached["mtime"] == folder_mtime:
                entries = cached["entries"]   # re-visit: O(1) (perf M4)
                _browse_cache.move_to_end(full)
        if entries is None:
            entries = []
            try:
                with os.scandir(full) as scandir_iter:
                    for entry in scandir_iter:
                        try:
                            if entry.is_junction():
                                continue   # H2: not a real subtree (scan.py)
                            if entry.is_dir(follow_symlinks=False):
                                kind = "dir"
                            elif entry.is_file(follow_symlinks=False):
                                kind = classify_kind(entry.name)
                            else:
                                continue
                            if kind == "other":
                                # Non-media files are deliberately not listed
                                # (the lightbox only ever sees entries that were
                                # listed, so they're simply out of scope).
                                continue
                            file_stats = entry.stat(follow_symlinks=False)
                            rel_path = os.path.relpath(entry.path, root).replace(os.sep, "/")
                            browse_entry = {
                                "name": entry.name,
                                "rel": rel_path,
                                "kind": kind,
                                "size": 0 if kind == "dir" else file_stats.st_size,
                                "mtime": int(file_stats.st_mtime),
                                "ctime": int(file_stats.st_mtime) if kind == "dir"
                                else creation_time(entry.path, file_stats),
                            }
                            entries.append(browse_entry)
                        except OSError:
                            continue
            except PermissionError:
                self.send_error_json(403, "permission denied")
                return
            entries.sort(key=lambda entry: (entry["kind"] != "dir", entry["name"].lower()))
            with _browse_cache_lock:
                slot = _browse_cache.get(full)
                if slot is not None and slot["mtime"] == folder_mtime:
                    slot["entries"] = entries
                else:
                    _browse_cache[full] = {"mtime": folder_mtime,
                                           "entries": entries}
                    while len(_browse_cache) > _BROWSE_CACHE_MAX:
                        _browse_cache.popitem(last=False)
        parent = None
        if rel_clean:
            parent = os.path.dirname(rel_clean) or ""
        # dur rides along from the durations DB (cache hits only — this hot
        # path never probes; the client batch-fetches the rest via
        # POST /api/durations).  Enriched at RESPONSE time, not stored in
        # _browse_cache, so a length that landed since the folder was
        # cached still shows without a folder-mtime change.  Copies only —
        # the cached list object is never mutated.
        known_dur = get_many([(entry["rel"], entry["mtime"])
                              for entry in entries if entry["kind"] == "video"])
        if known_dur:
            entries = [dict(entry, dur=known_dur[entry["rel"]])
                       if entry["rel"] in known_dur else entry
                       for entry in entries]
        self.send_response_body(200, {"path": rel_clean, "parent": parent,
                         "entries": entries})

    def api_preview(self, rel):
        """One composite JPEG for a folder tile (up to 4 newest frames).

        Served from the composite cache when it is ready; otherwise the
        folder is (re)started into the background warm-up (or, on a first
        sighting, a discovery job) and the client gets a 503 it should poll
        its way through via /api/preview-status.
        Without ffmpeg we cannot composite: a folder with at least one
        image falls back to passing the first image original through (same
        as the old per-image /thumb behaviour); a video-only folder gets a
        404 — a terminal state the client recognises (no more 503-forever
        loop)."""
        full, _ = safe_resolve(rel)
        if full is None or not os.path.isdir(full):
            self.send_error_json(404, "folder not found (or outside root)")
            return
        root = get_real_root()
        # a /preview request comes from a tile the client is showing:
        # enqueue its composite with priority
        items = get_folder_preview(full, root, priority=True)
        if items is None:
            # item list not computed yet — a discovery/warm job is queued;
            # the client's preview-status poll settles the tile
            self.send_error_json(503, "preview is still being generated; retry shortly")
            return
        if not items:
            self.send_error_json(404, "no previewable media in folder")
            return
        config = get_config()
        comp_path = None   # get_composite_path() is deterministic — cheap check
        try:
            candidate = get_composite_path(full, items,
                                           int(config["preview_width"]))
            if is_nonempty_file(candidate):   # one os.stat (perf M5)
                comp_path = candidate
        except Exception:
            comp_path = None
        if comp_path:
            try:
                with open(comp_path, "rb") as comp_file:
                    body = comp_file.read()
            except OSError:
                self.send_error_json(404, "preview read failed")
                return
            self.send_response_body(200, body, "image/jpeg",
                       extra_headers={"Cache-Control": "public, max-age=31536000"})
            return
        if not FFMPEG:
            for item in items:  # no compositor: pass the first image through
                if item.get("kind") != "image":
                    continue
                file_path = os.path.join(root, item["rel"].replace("/", os.sep))
                try:
                    file_stats = os.stat(file_path)
                except OSError:
                    continue
                ext = os.path.splitext(file_path)[1].lower()
                content_type = MIME_BY_EXT.get(ext) or "image/jpeg"
                self.serve_file(file_path, file_stats, content_type)
                return
            # A video-only folder can never produce a preview without
            # ffmpeg. Answer 404 (terminal, client stops retrying) instead
            # of 503 ("still generating" — which would loop forever).
            self.send_error_json(404, "preview unavailable (no ffmpeg, no image "
                             "in folder)")
            return
        self.send_error_json(503, "preview is still being generated; retry shortly")

    def api_preview_status(self, rel, query):
        """Generation status of the direct sub-folders' previews.

        Per sub-folder: "ready" (composite cached), "warming" (background
        build in flight), "failed" (attempted, not possible here) or
        "none" (no previewable media).  The client polls this while any
        folder is "warming" and shows a 'previews generating' note.
        """
        full, _ = safe_resolve(rel)
        if full is None or not os.path.isdir(full):
            self.send_response_body(200, {"folders": {}, "warming": 0})
            return
        root = get_real_root()
        preview_width = int(get_config()["preview_width"])
        # the client reports which folder tiles are on screen (vis=, comma-
        # separated rels); those get their composite builds queued with
        # priority so the visible window fills in before the rest
        vis_raw = (query.get("vis") or [""])[0].strip()
        vis_names = set()
        if vis_raw:
            vis_names = {part.rsplit("/", 1)[-1]
                         for part in vis_raw.split(",") if part.strip()}
        folders = {}
        warming = 0
        try:
            with os.scandir(full) as scandir_iter:
                for entry in scandir_iter:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    # H1 fix: use get_folder_preview (not the read-only
                    # get_current_items) so a sub-folder that was never
                    # enqueued is enqueued here too — every folder with
                    # media is therefore either ready, warming, or truly
                    # failed.  "failed" can no longer fire transiently.
                    items = get_folder_preview(entry.path, root,
                                               priority=entry.name in vis_names)
                    with _preview_lock:
                        is_warming = entry.path in _warming
                        is_failed = entry.path in _preview_failed
                    if items is None:
                        # item list unknown: a discovery job is queued (or
                        # a terminal mark blocks re-enqueueing) — report
                        # warming so the client keeps polling; is_failed
                        # settles the tile as failed instead
                        if is_failed:
                            folders[entry.name] = "failed"
                        else:
                            folders[entry.name] = "warming"
                            warming += 1
                        continue
                    if not items:
                        folders[entry.name] = "none"
                        continue
                    if not FFMPEG:
                        # No compositor: image folders still get a working
                        # pass-through preview via /preview (honest "ready"),
                        # video-only folders can never produce one ("failed").
                        if any(item.get("kind") == "image" for item in items):
                            folders[entry.name] = "ready"
                        else:
                            folders[entry.name] = "failed"
                    elif composite_exists(entry.path, items, preview_width):
                        folders[entry.name] = "ready"
                    elif is_warming:
                        folders[entry.name] = "warming"
                        warming += 1
                    elif is_failed:
                        # terminal: the build was attempted and failed
                        folders[entry.name] = "failed"
                    else:
                        # not built yet and not warming — the enqueue above
                        # guarantees this is transient; report it as
                        # "warming" so the client keeps polling instead of
                        # latching a permanent failure (H1).
                        folders[entry.name] = "warming"
                        warming += 1
        except OSError:
            self.send_response_body(200, {"folders": {}, "warming": 0})
            return
        self.send_response_body(200, {"folders": folders, "warming": warming})

    def api_thumb(self, rel, query):
        """Thumbnail for a media file: cached JPEG when configured,
        otherwise the original passed through (images).

        Generation is a background task (the scan-driven warm pass), never
        a request-thread job: a cache miss answers 503 and the client
        retries until the warm pass lands the artifact."""
        full, _ = safe_resolve(rel)
        if full is None or not os.path.isfile(full):
            self.send_error_json(404, "file not found (or outside root)")
            return
        kind = classify_kind(full)
        if kind not in ("image", "video"):
            self.send_error_json(415, "not a media file")
            return
        try:
            file_stats = os.stat(full)
        except OSError:
            self.send_error_json(404, "file not found")
            return
        config = get_config()
        width = int(config["thumb_width"])
        # Optional client-requested width (cards request the configured
        # thumb_width, so they get a small cached JPEG instead of a
        # full-size image).  When a width is requested, even *small*
        # originals are downscaled instead of passed through — for a tile
        # the pixel size, not the file size, is what matters.
        width_param = (query.get("w") or [""])[0].strip()
        force_small = False
        if width_param:
            try:
                width = max(64, min(1280, int(width_param)))
                force_small = True
            except ValueError:
                pass
        if (kind == "image" and (not config["image_downscale"]
                                 or file_stats.st_size < 1_500_000)
                and not (force_small and config["image_downscale"])):
            self.serve_file(full, file_stats, get_image_ctype(full))
            return
        if not FFMPEG:
            # no compositor: images pass through, posters can never exist
            if kind == "image":
                self.serve_file(full, file_stats, get_image_ctype(full))
            else:
                self.send_error_json(404, "thumbnail unavailable")
            return
        thumb_path = get_thumb_cache_path(full, file_stats.st_size,
                                          int(file_stats.st_mtime),
                                          width, kind)
        if not is_nonempty_file(thumb_path):
            # the background pass hasn't landed it yet — 503, never a
            # synchronous ffmpeg run in this request thread. The miss is a
            # visibility signal: queue a high-priority build so the tile the
            # client is showing fills in ahead of the scan-order warm pass.
            enqueue_thumb_priority(full, file_stats.st_size,
                                   int(file_stats.st_mtime), width, kind)
            self.send_error_json(503, "thumbnail is still being generated; retry shortly")
            return
        try:
            with open(thumb_path, "rb") as thumb_file:
                body = thumb_file.read()
        except OSError:
            self.send_error_json(404, "thumbnail read failed")
            return
        self.send_response_body(200, body, "image/jpeg",
                   extra_headers={"Cache-Control": "public, max-age=31536000"})

    def api_file(self, rel):
        """The full original file, with HTTP Range support (video seek)."""
        full, _ = safe_resolve(rel)
        if full is None or not os.path.isfile(full):
            self.send_error_json(404, "file not found (or outside root)")
            return
        try:
            file_stats = os.stat(full)
        except OSError:
            self.send_error_json(404, "file not found")
            return
        content_type = MIME_BY_EXT.get(os.path.splitext(full)[1].lower())
        if content_type is None:
            content_type, _ = mimetypes.guess_type(full)
            content_type = content_type or "application/octet-stream"
        self.serve_file(full, file_stats, content_type)

    def serve_file(self, full, file_stats, content_type):
        """Stream a file with HTTP Range support (video seek + M4).

        Single-range requests keep the zero-copy sendfile path; multi-range
        requests get a proper ``multipart/byteranges`` 206; unsatisfiable
        ranges get 416; unparseable headers are ignored per RFC 9110
        (full 200).  ``Content-Length`` is always exact, so keep-alive
        framing stays correct in every branch.
        """
        size = file_stats.st_size
        spans = _parse_range_header(self.headers.get("Range"), size)
        if spans is not None and not spans:
            # well-formed header, nothing satisfiable (e.g. start >= size)
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if spans is None:
            # no / ignored Range header → full representation
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._send_file_body(full, [(0, size - 1)] if size else [])
            return

        if len(spans) == 1:
            start, end = spans[0]
            self.send_response(206)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._send_file_body(full, [(start, end)])
            return

        # M4: multi-range → multipart/byteranges 206 (RFC 9110 §14.3.1)
        boundary = _multipart_boundary()
        part_heads = []
        total = 0
        for start, end in spans:
            head = (f"--{boundary}\r\n"
                    f"Content-Type: {content_type}\r\n"
                    f"Content-Range: bytes {start}-{end}/{size}\r\n"
                    f"\r\n").encode("utf-8")
            part_heads.append(head)
            total += len(head) + (end - start + 1) + 2   # +2: CRLF separator
        closing = f"--{boundary}--\r\n".encode("utf-8")
        total += len(closing)
        self.send_response(206)
        self.send_header("Content-Type",
                         f"multipart/byteranges; boundary={boundary}")
        self.send_header("Content-Length", str(total))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._send_multipart_body(full, spans, part_heads, closing)

    def _send_file_body(self, full, spans):
        """Write the bytes of one or more inclusive (start, end) spans.

        Zero-copy os.sendfile where the platform supports it (perf L2):
        the old 64 KB read/write loop spent real CPU on LAN video
        streaming.  If sendfile is unavailable, or fails before sending
        a single byte, fall back to a 1 MB read loop.
        """
        if not spans:
            return
        start, end = spans[0]
        length = end - start + 1
        in_fd = None
        try:
            in_fd = os.open(full, os.O_RDONLY)
            sent = 0
            try:
                while sent < length:
                    written = os.sendfile(self.request.fileno(), in_fd,
                                          offset=start + sent,
                                          count=length - sent)
                    if written == 0:
                        break      # file shrank after the stat — send the rest we have
                    sent += written
                return
            except AttributeError:
                pass               # no os.sendfile (Windows) — use the read loop
            except _CONN_ERRORS:
                raise
            except OSError:
                if sent:
                    self.close_connection = True   # partially sent: the stream
                    return                         # can't rewind — drop the connection
        finally:
            if in_fd is not None:
                try:
                    os.close(in_fd)
                except OSError:
                    pass
        chunk_size = 1 << 20
        with open(full, "rb") as file_to_serve:
            file_to_serve.seek(start)
            remaining = length
            while remaining > 0:
                chunk_data = file_to_serve.read(min(chunk_size, remaining))
                if not chunk_data:
                    break
                self.wfile.write(chunk_data)
                remaining -= len(chunk_data)

    def _send_multipart_body(self, full, spans, part_heads, closing):
        """Write a multipart/byteranges body (M4): part headers + bytes +
        CRLF separators + closing boundary.  Uses the same sendfile/read-loop
        fallback strategy as _send_file_body()."""
        chunk_size = 1 << 20
        if hasattr(os, "sendfile"):
            # sendfile path: absolute offset per call (offset=0 would mean
            # "from the start of the file", not "from the current position")
            in_fd = None
            try:
                in_fd = os.open(full, os.O_RDONLY)
                for head, (start, end) in zip(part_heads, spans):
                    self.wfile.write(head)
                    remaining = end - start + 1
                    pos = start
                    while remaining > 0:
                        piece = os.sendfile(self.request.fileno(), in_fd,
                                            offset=pos, count=remaining)
                        if piece == 0:
                            break      # file shrank after the stat
                        pos += piece
                        remaining -= piece
                    self.wfile.write(b"\r\n")
                self.wfile.write(closing)
                return
            except _CONN_ERRORS:
                raise
            finally:
                if in_fd is not None:
                    try:
                        os.close(in_fd)
                    except OSError:
                        pass
        # read-loop fallback: no os.sendfile (Windows) — stream each span
        with open(full, "rb") as file_to_serve:
            for head, (start, end) in zip(part_heads, spans):
                self.wfile.write(head)
                file_to_serve.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk_data = file_to_serve.read(min(chunk_size, remaining))
                    if not chunk_data:
                        break
                    self.wfile.write(chunk_data)
                    remaining -= len(chunk_data)
                self.wfile.write(b"\r\n")
            self.wfile.write(closing)


# ---------------------------------------------------------------------------
# 6. Server
# ---------------------------------------------------------------------------

class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Server: HTTP SERVER — threads per connection.

    Silences traceback dumps for ordinary client-side connection aborts
    (browsers routinely kill streams mid-video-preview or on navigate);
    anything unexpected still goes to the log."""

    def handle_error(self, request, client_address):
        exc = sys.exception()   # the handled exception (Python 3.12+)
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError,
                            ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)
