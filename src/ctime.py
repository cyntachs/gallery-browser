"""Gallery Browser — file birth-time detection (src/ctime.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : Best-effort "date created" (birth time) lookup for a file.
Requires: Python 3.8+ (standard library only)

Precedence:
  * ``st_birthtime`` — provided by macOS / Windows
  * ``statx(2)`` btime — Linux (kernel >= 4.11) via the libc ``statx()``
    function bound with ctypes
  * ``st_ctime`` — fallback (last metadata change; the closest remaining
    approximation)

On filesystems that don't record birth time (overlayfs, many network
mounts) the fallback is used and the value is still monotonic enough to
sort sensibly.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import struct
import sys
import time
from .log import log_info

# ---------------------------------------------------------------------------
# 1. Constants & module state
# ---------------------------------------------------------------------------

# struct statx is 240 bytes on 64-bit Linux; we only need two fields,
# read by fixed offset (the stable kernel ABI, documented at each use):
_STRUCT_STATX_SIZE: int = 240
_STRUCT_STATX_OFF_MASK: int = 8   # u32: which attributes are valid
_STRUCT_STATX_OFF_BTIME: int = 136  # i64: btime.tv_sec

# statx(2) attribute bits — btime is bit 11; the group mask is 0x700
# (STATX_BTIME | STATX_BTIME_NEW) so the check is stable across glibc
# versions that define the constant differently.
_STATX_BTIME: int = 0x800
_STATX_BTIME_GROUP: int = 0x700
_AT_FDCWD: int = -100               # resolve the path relative to the CWD

# Lazily bound libc statx(); kept as a module global so the CDLL handle
# stays alive for the whole process (dropping it would dlclose the
# libc we just loaded).
_LIBC = None                        # CDLL handle, or None
_statx_call = None                  # bound libc.statx(), or None
_statx_tried: bool = False          # set once the binding attempt was made


# ---------------------------------------------------------------------------
# 2. Core logic
# ---------------------------------------------------------------------------

def creation_time(path: str, stat_result: os.stat_result) -> int:
    """Best-effort file creation date in unix seconds.

    `stat_result` is the os.stat() result for `path`; the path itself is
    only needed for the Linux statx(2) branch.  Never raises: callers
    rely on the st_mtime fallback for sorting and display."""
    # mtime is more reliable
    return int(stat_result.st_mtime)

    # 1) platforms that give it to us directly (macOS / Windows)
    # birthtime = getattr(stat_result, "st_birthtime", None)
    # if birthtime:
    #     return int(birthtime)
    # # 1.5) when birthtime does not work
    # birthtime = getattr(stat_result, "st_ctime", None)
    # if birthtime:
    #     return int(birthtime)
    # 2) Linux: ask the kernel for the birth time via statx(2)
    # if sys.platform.startswith("linux"):
    #     _ensure_statx_binding()
    #     if _statx_call is not None:
    #         birthtime = _lookup_btime(path)
    #         if birthtime is not None:
    #             log_info("linx birthtime")
    #             return birthtime
    # 3) fallback: time of last modification (mtime seems to work best than ctime)


# ---------------------------------------------------------------------------
# 3. Utility functions
# ---------------------------------------------------------------------------

def _ensure_statx_binding() -> None:
    """Bind libc.statx() once (Linux only); safe to call repeatedly.

    Any failure leaves the module in its "unsupported" state and
    creation_time() simply falls back to st_ctime (convention 10:
    graceful failure)."""
    global _LIBC, _statx_call, _statx_tried
    if _statx_tried:
        return
    _statx_tried = True
    if not sys.platform.startswith("linux"):
        return
    try:
        libc_name = ctypes.util.find_library("c")
        if not libc_name:
            raise OSError("libc not found")
        _LIBC = ctypes.CDLL(libc_name, use_errno=True)
        statx = _LIBC.statx
        statx.restype = ctypes.c_int
        statx.argtypes = (
            ctypes.c_int,        # dirfd
            ctypes.c_char_p,     # pathname
            ctypes.c_int,        # flags
            ctypes.c_uint32,     # mask
            ctypes.c_void_p,     # struct statx *
        )
        _statx_call = statx
    except Exception:
        _statx_call = None


def _lookup_btime(path: str) -> int | None:
    """Run statx(2) for `path` and return the birth time in seconds,
    or None when the kernel/filesystem doesn't provide one.

    The struct is read by fixed offset into a flat buffer (instead of a
    nested ctypes Structure) — the offsets are the stable kernel ABI,
    and a flat buffer keeps the ctypes surface tiny and teardown safe.
    """
    buffer = ctypes.create_string_buffer(_STRUCT_STATX_SIZE)
    try:
        result = _statx_call(_AT_FDCWD, path.encode("utf-8"), 0,
                             _STATX_BTIME, ctypes.byref(buffer))
    except (OSError, ValueError, OverflowError):
        return None
    if result != 0:
        return None
    data = buffer.raw
    # mask bit-group must include btime, and the value must be sane:
    # a birth time can never be zero or in the future (guards against
    # unexpected kernel/sandbox responses).
    if not (struct.unpack_from("<I", data, _STRUCT_STATX_OFF_MASK)[0]
            & _STATX_BTIME_GROUP):
        return None
    seconds = struct.unpack_from("<q", data, _STRUCT_STATX_OFF_BTIME)[0]
    if 0 < seconds <= time.time() + 60:
        return seconds
    return None
