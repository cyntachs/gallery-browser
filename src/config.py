"""Gallery Browser — configuration & path safety (src/config.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : Constants, config.json handling, and root/path safety helpers.
Requires: Python 3.8+ (standard library only)

Everything that knows *where* the program lives and *what* it's locked to
lives here, so the other modules stay focused on their single job.
"""

from __future__ import annotations

import json
import os
import threading
import time

from .log import log_warn


# ---------------------------------------------------------------------------
# 1. Global constants & configuration
# ---------------------------------------------------------------------------

VERSION: str = "1.3.0"

# src/ sits inside the program folder; BASE_DIR is that folder, so that
# config.json and cache/ are always created next to the launcher script.
SRC_DIR: str = os.path.dirname(os.path.abspath(__file__))
BASE_DIR: str = os.path.dirname(SRC_DIR)

CONFIG_PATH: str = os.path.join(BASE_DIR, "config.json")
CACHE_DIR: str = os.path.join(BASE_DIR, "cache")
THUMB_DIR: str = os.path.join(CACHE_DIR, "thumbs")
SCAN_CACHE_PATH: str = os.path.join(CACHE_DIR, "scan.json")
DURATIONS_DB_PATH: str = os.path.join(CACHE_DIR, "durations.db")
WEBUI_DIR: str = os.path.join(SRC_DIR, "webui")

# file extensions counted as media (lower-case, dot included)
IMAGE_EXTS: set = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".avif", ".heic", ".heif", ".svg", ".ico",
}
VIDEO_EXTS: set = {
    ".mp4", ".m4v", ".webm", ".mkv", ".mov", ".avi", ".wmv", ".flv",
    ".mpg", ".mpeg", ".ogv", ".ts", ".m2ts", ".3gp",
}

# explicit types so playback works even where mimetypes has no mapping
MIME_BY_EXT: dict = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv", ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg", ".ogv": "video/ogg", ".m2ts": "video/mp2t",
    ".ts": "video/mp2t", ".3gp": "video/3gpp",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".avif": "image/avif",
    ".heic": "image/heic", ".heif": "image/heif", ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}

# hard safety caps for generated artefacts / index size
MAX_SCAN_ENTRIES: int = 100000
MAX_THUMB_BYTES: int = 8 * 1024 * 1024
# Cache hygiene (review M3): generated artefacts (thumbnails, folder
# composites) are keyed by content-independent stamps, so every in-place
# file edit, width change or vanished file orphans the old artefact —
# nothing else ever removes it.  The warm passes sweep artefacts whose
# mtime (= generation time; access times are not reliable on Windows) is
# older than this, so cache/ cannot grow without bound.  A swept artefact
# is regenerated on demand (the priority queues) or by the next warm pass,
# so a false positive costs one ffmpeg run — not a missing image.
MAX_ARTIFACT_AGE_DAYS: int = 30

# ---------------------------------------------------------------------------
# per-user UI settings (persisted in config.json under "settings")
# ---------------------------------------------------------------------------
SETTINGS_DEFAULTS: dict = {
    # keep the scroll position when navigating between folders
    # (False = always start a new folder at the top, browser-like)
    "preserve_scroll": False,
    # header shows the full directory path (True) or just the folder name
    "full_path_header": True,
    # show a small grid of the folder's most recent media on folder tiles
    # (False = plain folder icon; use on weaker hardware)
    "folder_preview": True,
}

DEFAULTS: dict = {
    "root_dir": "",            # empty → directory the server was started in
    "host": "127.0.0.1",       # use 0.0.0.0 to allow LAN access
    "port": 8377,
    "thumb_width": 640,        # width of generated thumbnails / posters
    "preview_width": 480,      # width of the composite folder-preview image
                               # (browse tiles; 2x2 grid, 16:10)
    "scan_ttl": 60,            # seconds the gallery scan cache is reused
    "image_downscale": True,   # use ffmpeg (if present) to shrink big images
    "settings": dict(SETTINGS_DEFAULTS),
}

# live config + its guard lock (the only mutable state in this module)
_cfg_lock: threading.Lock = threading.Lock()
_config: dict = dict(DEFAULTS)
_config["settings"] = dict(SETTINGS_DEFAULTS)


# ---------------------------------------------------------------------------
# 2. Core logic — config load / save / access
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """Read config.json (if any) over the defaults into the live config.

    Corrupt/unreadable files are tolerated: the server must start even
    with a half-written config.json, falling back to defaults.
    """
    global _config
    with _cfg_lock:
        data: dict = {}
        if os.path.isfile(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
                    data = json.load(config_file)
            except Exception:
                data = {}
        config = dict(DEFAULTS)
        config["settings"] = dict(SETTINGS_DEFAULTS)
        for key in DEFAULTS:
            if key == "settings":
                continue      # merged separately below (type-checked)
            if key in data and data[key] not in (None, ""):
                config[key] = data[key]
        if not config["root_dir"]:
            config["root_dir"] = os.getcwd()
        # merge saved settings over the defaults (bools only)
        saved_settings = data.get("settings")
        if isinstance(saved_settings, dict):
            for key in SETTINGS_DEFAULTS:
                if key in saved_settings:
                    config["settings"][key] = bool(saved_settings[key])
        _config = config
        return config


def save_config() -> None:
    """Persist the live config to config.json; never fatal (convention 10:
    graceful failure — log, notify, keep running)."""
    with _cfg_lock:
        config = dict(_config)
        config["settings"] = dict(_config["settings"])
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as config_file:
            json.dump(config, config_file, indent=2)
    except Exception as exc:
        log_warn("could not save config.json: %r" % (exc,), "CFG")


def get_config() -> dict:
    """Return a snapshot copy of the live config.

    The caller can read any field without holding the lock; later changes
    to the live config are not visible in the returned copy.
    """
    with _cfg_lock:
        snapshot = dict(_config)
        snapshot["settings"] = dict(_config["settings"])
        return snapshot


def merge_settings(patch: object) -> None:
    """Merge a dict of user settings into the live config (known keys only,
    coerced to bool). Non-dict input is ignored."""
    if not isinstance(patch, dict):
        return
    with _cfg_lock:
        current = dict(_config["settings"])
        for key in SETTINGS_DEFAULTS:
            if key in patch:
                current[key] = bool(patch[key])
        _config["settings"] = current


def set_root(root_dir: str) -> None:
    """Point the live config at a new root directory."""
    set_value("root_dir", root_dir)


def set_value(key: str, value: object) -> None:
    """Set one key of the live config (caller persists via save_config())."""
    with _cfg_lock:
        _config[key] = value


# ---------------------------------------------------------------------------
# 3. Utility functions — file checks, dirs, root/path safety
# ---------------------------------------------------------------------------

def is_nonempty_file(path: str) -> bool:
    """True when `path` is a regular file with size > 0.

    One os.stat() instead of os.path.isfile() + os.path.getsize() (two
    syscalls): this check runs per tile on hot paths (thumbnail/composite
    cache lookups, preview-status polls) — perf review M5.  os.stat and
    os.path.isfile agree on symlink semantics (both follow links).
    """
    try:
        file_stats = os.stat(path)
    except OSError:
        return False
    return file_stats.st_size > 0


def ensure_cache_dirs() -> None:
    """Create cache/ and cache/thumbs/ (no-op when they already exist)."""
    # THUMB_DIR lives inside CACHE_DIR, so creating it creates CACHE_DIR too.
    os.makedirs(THUMB_DIR, exist_ok=True)


def prune_stale_artifacts(dir_path: str, max_age_seconds: float,
                          part_max_age_seconds: float = 3600.0) -> int:
    """Delete artefacts older than `max_age_seconds` from `dir_path` (plus
    ".part" leftovers older than `part_max_age_seconds`); returns the number
    removed.  Never raises — cache hygiene is best-effort (convention 10).

    Age is judged by the file's mtime (= generation time): access times are
    not reliable on Windows, and generation time is exactly what identifies
    orphans — a still-valid artefact's mtime is refreshed whenever it is
    regenerated, and the warm passes regenerate everything currently in the
    scan.  The generous ".part" window protects an encode that is in flight
    right now (a crash mid-encode leaves the artefact behind forever)."""
    removed = 0
    try:
        names = os.listdir(dir_path)
    except OSError:
        return 0                     # directory missing/removed — nothing to do
    now = time.time()
    for name in names:
        full_path = os.path.join(dir_path, name)
        try:
            file_stats = os.stat(full_path)
        except OSError:
            continue                 # vanished mid-sweep — nothing to remove
        age_limit = (part_max_age_seconds if name.endswith(".part")
                     else max_age_seconds)
        if now - file_stats.st_mtime > age_limit:
            try:
                os.remove(full_path)
                removed += 1
            except OSError:
                pass                 # in use / already gone — next sweep retries
    return removed


def get_real_root() -> str:
    """The root directory as an absolute, symlink-resolved path."""
    return os.path.realpath(get_config()["root_dir"])


def safe_resolve(rel: object) -> tuple:
    """Map a (possibly relative) path to a real path inside the root.

    Returns (full_path, rel_clean) or (None, None) when the target escapes
    the root — the single escape-hatch check for every endpoint that takes
    a user-supplied path.
    """
    root = get_real_root()
    rel = (rel or "").replace("\\", "/")
    if os.path.isabs(rel):
        full = os.path.realpath(rel)
    else:
        full = os.path.realpath(os.path.join(root, rel))
    if full != root:
        # The containment prefix must not gain a second separator when the
        # root already ends with one: for a bare-"/" root, "/" + os.sep
        # would be "//", and for a Windows drive root ("C:\") it would be
        # "C:\\" — both match nothing, so every path (i.e. everything)
        # under the root would be rejected (review finding H2).
        root_prefix = root if root.endswith(os.sep) else root + os.sep
        if not full.startswith(root_prefix):
            return None, None
    try:
        rel_clean = os.path.relpath(full, root).replace(os.sep, "/")
    except ValueError:
        return None, None
    return full, (rel_clean if rel_clean != "." else "")


def classify_kind(name: str) -> str:
    """Classify a file name by extension: "image" | "video" | "other"."""
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return "other"
