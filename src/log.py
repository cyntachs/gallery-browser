"""Gallery Browser — centralized logging helper (src/log.py)

Program : Gallery Browser (Tailwind edition) — portable gallery file browser
Author  : cyntachs
Summary : Single, tagged logging/debug entry point for the whole server.
Requires: Python 3.8+ (standard library only)

Programming convention 11 (Observability and Debugging): no module may
write sys.stdout/sys.stderr directly — everything goes through this
helper so output has one consistent format, carries a contextual tag
([HTTP], [SCAN], ...), and verbose detail can be gated behind a debug
flag so production runs stay clean.
"""

from __future__ import annotations

import sys

# Debug gate (convention 11: "flags to gate console output"): main()
# flips this on for --debug; until then log_debug() is a no-op so the
# server never spams stderr in normal operation.
_is_debug_enabled: bool = False


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def set_debug(enabled: bool) -> None:
    """Turn verbose debug logging on or off (process-wide)."""
    global _is_debug_enabled
    _is_debug_enabled = bool(enabled)


def is_debug_enabled() -> bool:
    """True while verbose debug logging is on."""
    return _is_debug_enabled


# ---------------------------------------------------------------------------
# level helpers
# ---------------------------------------------------------------------------

def log_info(message: str, tag: str = "APP") -> None:
    """User-facing information (stdout): the startup banner, one-offs.

    Always emitted — this is what an operator watching the console sees.
    """
    sys.stdout.write("[%s] %s\n" % (tag, message))
    sys.stdout.flush()


def log_warn(message: str, tag: str = "APP") -> None:
    """A non-fatal problem worth surfacing (stderr). Always emitted."""
    sys.stderr.write("[WARN][%s] %s\n" % (tag, message))
    sys.stderr.flush()


def log_error(message: str, tag: str = "APP") -> None:
    """A failure of an operation that was caught and recovered from
    (stderr). Always emitted; the server keeps running."""
    sys.stderr.write("[ERROR][%s] %s\n" % (tag, message))
    sys.stderr.flush()


def log_debug(message: str, tag: str = "APP") -> None:
    """Verbose detail (stderr), emitted only while debug mode is on —
    the gate that keeps production stderr clean (convention 11)."""
    if _is_debug_enabled:
        sys.stderr.write("[DBG][%s] %s\n" % (tag, message))
        sys.stderr.flush()
