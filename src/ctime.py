"""Best-effort file *creation* time (birth time) detection.

Precedence:
  * ``st_birthtime`` — provided by macOS / Windows
  * ``statx(2)`` btime — Linux (kernel >= 4.11, glibc exposes it via ctypes)
  * ``st_ctime``     — fallback (metadata change time; closest approximation)

On filesystems that don't record birth time (overlayfs, many network
mounts) the fallback is used and the value is still monotonic enough to
sort sensibly.
"""

import sys

_statx_btime = None
if sys.platform.startswith("linux"):
    try:
        import ctypes
        import ctypes.util
        _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)

        class _StatxTimestamp(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long),
                        ("tv_nsec", ctypes.c_uint),
                        ("__reserved", ctypes.c_int)]

        class _Statx(ctypes.Structure):
            _fields_ = [
                ("stx_mask", ctypes.c_uint),
                ("stx_blksize", ctypes.c_uint),
                ("stx_attributes", ctypes.c_uint),
                ("stx_nlink", ctypes.c_uint),
                ("stx_uid", ctypes.c_uint),
                ("stx_gid", ctypes.c_uint),
                ("stx_mode", ctypes.c_uint),
                ("__reserved0", ctypes.c_uint),
                ("stx_ino", ctypes.c_ulonglong),
                ("stx_size", ctypes.c_ulonglong),
                ("stx_blocks", ctypes.c_ulonglong),
                ("stx_attributes_mask", ctypes.c_ulonglong),
                ("stx_ctime", _StatxTimestamp),
                ("stx_atime", _StatxTimestamp),
                ("stx_mtime", _StatxTimestamp),
                ("stx_btime", _StatxTimestamp),
                ("__spare", ctypes.c_uint8 * 128),
            ]

        _STATX_BTIME = 0x800

        def _statx_btime(path):
            buf = _Statx()
            if _libc.statx(0, path, 0, _STATX_BTIME,
                           ctypes.byref(buf)) == 0 \
                    and (buf.stx_mask & _STATX_BTIME) and buf.stx_btime.tv_sec:
                return int(buf.stx_btime.tv_sec)
            return None
    except Exception:
        _statx_btime = None


def creation_time(path, stat_result):
    """Best-effort file creation date in unix seconds.

    `stat_result` is the os.stat() result for `path`; the path itself is
    only needed for the Linux statx(2) branch."""
    birthtime = getattr(stat_result, "st_birthtime", None)   # macOS / Windows
    if birthtime:
        return int(birthtime)
    if _statx_btime is not None:             # Linux statx(2)
        birthtime = _statx_btime(path)
        if birthtime:
            return birthtime
    return int(stat_result.st_ctime)         # closest remaining approximation
