"""Recursive gallery scan (media index) with an on-disk cache.

Gallery mode needs *every* media file under the root; walking the tree on
every page load would be slow on large libraries, so the scan result is
cached in ``cache/scan.json`` and reused until it's older than ``scan_ttl``
seconds or the root changes.
"""

import json
import os
import time

from .config import (
    MAX_SCAN_ENTRIES,
    SCAN_CACHE_PATH,
    ensure_cache_dirs,
    get_config,
    kind_of,
)
from .ctime import creation_time


def scan_root(root, max_entries=MAX_SCAN_ENTRIES):
    """Walk the root tree and return the list of media files (unsorted)."""
    entries = []
    stack = [root]
    while stack and len(entries) < max_entries:
        dir_path = stack.pop()
        try:
            dir_items = os.scandir(dir_path)
        except OSError:
            continue
        with dir_items:
            subdirs = []
            for dirent in dir_items:
                try:
                    if dirent.is_dir(follow_symlinks=False):
                        subdirs.append(dirent.path)
                        continue
                    if not dirent.is_file(follow_symlinks=False):
                        continue
                    kind = kind_of(dirent.name)
                    if kind not in ("image", "video"):
                        continue
                    file_stats = dirent.stat(follow_symlinks=False)
                    rel_path = os.path.relpath(dirent.path, root).replace(os.sep, "/")
                    entries.append({
                        "name": dirent.name,
                        "rel": rel_path,
                        "kind": kind,
                        "size": file_stats.st_size,
                        "mtime": int(file_stats.st_mtime),
                        "ctime": creation_time(dirent.path, file_stats),
                    })
                except OSError:
                    continue
        stack.extend(subdirs)
    entries.sort(key=lambda entry: entry["name"].lower())
    return entries


def _gallery_sorted(entries, sort_key, direction):
    """Sort the (cached) gallery list without mutating it.

    `sort_key` is name | size | ctime | kind; `direction` is 1 (ascending)
    or -1 (descending)."""
    if sort_key == "size":
        entries = sorted(entries,
                         key=lambda entry: (entry.get("size") or 0, entry["name"].lower()))
    elif sort_key == "ctime":
        entries = sorted(entries, key=lambda entry: (
            (entry.get("ctime") or entry.get("mtime") or 0), entry["name"].lower()))
    elif sort_key == "kind":
        entries = sorted(entries,
                         key=lambda entry: (entry.get("kind") or "", entry["name"].lower()))
    else:  # name
        entries = sorted(entries, key=lambda entry: entry["name"].lower())
    if direction < 0:
        entries = entries[::-1]
    return entries


def get_gallery(root, filter_text="", offset=0, limit=300,
                sort="name", direction=1, kind="all"):
    """Return (entries_page, total). Uses an on-disk scan cache.

    Sorting, text filtering and the media-type filter are applied to the
    *entire* set before pagination, so every page is ordered and filtered
    consistently.

    `direction` is 1 (ascending) or -1 (descending); `kind` is
    all | image | video; `filter_text` is matched case-insensitively
    against each file name.
    """
    now = time.time()
    cache_ttl = float(get_config().get("scan_ttl", 60))
    cache = None
    try:
        with open(SCAN_CACHE_PATH, "r", encoding="utf-8") as cache_file:
            cache = json.load(cache_file)
    except Exception:
        cache = None
    if (cache and cache.get("v") == 1 and cache.get("root") == root
            and now - float(cache.get("t", 0)) < cache_ttl
            and isinstance(cache.get("entries"), list)):
        all_entries = cache["entries"]
    else:
        all_entries = scan_root(root)
        try:
            ensure_cache_dirs()
            with open(SCAN_CACHE_PATH, "w", encoding="utf-8") as cache_file:
                json.dump({"v": 1, "root": root, "t": now,
                           "entries": all_entries}, cache_file)
        except Exception:
            pass

    if filter_text:
        filter_lower = filter_text.lower()
        all_entries = [entry for entry in all_entries
                       if filter_lower in entry["name"].lower()]
    if kind in ("image", "video"):
        all_entries = [entry for entry in all_entries if entry.get("kind") == kind]
    all_entries = _gallery_sorted(all_entries, sort, direction)

    total = len(all_entries)
    offset = max(0, min(int(offset), total))
    limit = max(1, min(int(limit), 2000))
    return all_entries[offset:offset + limit], total


def clear_scan_cache():
    try:
        os.remove(SCAN_CACHE_PATH)
    except OSError:
        pass
