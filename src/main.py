"""Gallery Browser — command-line entry point (src/main.py)

Program : Gallery Browser — portable gallery file browser
Author  : cyntachs
Summary : Parse args, load config, start the HTTP server, serve.
Requires: Python 3.12+ (standard library only; checked at startup)

Exit codes:
  0  normal shutdown (Ctrl+C)
  2  command-line usage error (argparse)
  3  --root directory missing or not a directory
  4  TCP port could not be bound (in use / not permitted)
  5  Python version too old (checked in src/__init__.py)
  1  any other unexpected startup failure
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser

from .config import (
    VERSION,
    CONFIG_PATH,
    CACHE_DIR,
    DEFAULTS,
    ensure_cache_dirs,
    get_config,
    load_config,
    get_real_root,
    save_config,
    set_root,
    set_value,
)
from .httpd import Handler, QuietThreadingHTTPServer
from .log import log_warn, set_debug
from .scan import prescan
from .thumbnails import FFMPEG


# ---------------------------------------------------------------------------
# 1. Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    """Create the environment, start the server, enter the main loop
    (convention 13: three-phase startup). Returns the process exit code."""

    # -- phase 1: command line + application environment -------------------
    parser = argparse.ArgumentParser(
        description="Portable gallery file browser (Python stdlib only).")
    parser.add_argument("--root", help="root directory the browser is locked to")
    parser.add_argument("--port", type=int, help="TCP port to listen on")
    parser.add_argument("--host", help="interface to bind (127.0.0.1 or 0.0.0.0)")
    parser.add_argument("--open", action="store_true",
                        help="open the web UI in a browser on start")
    parser.add_argument("--debug", action="store_true",
                        help="verbose [DBG] logging to stderr")
    args = parser.parse_args()   # usage errors exit 2 (argparse)

    # flip the process-wide debug gate before anything else runs, so debug
    # output emitted during startup (config load, prescan) is captured too
    set_debug(args.debug)

    load_config()
    if args.root:
        if not os.path.isdir(args.root):
            # distinct exit code (3) so a bad --root is distinguishable
            # from a CLI misuse (2) in scripts/automation
            print(f"[Error]: --root directory does not exist: {args.root}",
                  file=sys.stderr)
            return 3
        set_root(os.path.abspath(args.root))
    if args.port:
        set_value("port", args.port)
    if args.host:
        set_value("host", args.host)
    save_config()
    ensure_cache_dirs()
    # First gallery scan in the background right away (perf M3): the root is
    # known, so the first /api/gallery request usually finds a ready scan
    # instead of paying for a full tree walk in its own request thread.
    prescan(get_real_root())

    # -- phase 2: bring up the service -------------------------------------
    config = get_config()
    try:
        port = int(config["port"])
    except (TypeError, ValueError):
        # a corrupted config.json must not take the server down at startup
        log_warn("[CONFIG] invalid port in config.json, using %d"
                 % int(DEFAULTS["port"]))
        port = int(DEFAULTS["port"])
    host = config["host"]
    try:
        httpd = QuietThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        # distinct exit code (4): the port is taken or not permitted
        print(f"[Error]: cannot listen on {host}:{port} — {exc}",
              file=sys.stderr)
        return 4

    # startup banner: user-facing feedback (not debug output), so stdout
    url = f"http://{host if host != '0.0.0.0' else '127.0.0.1'}:{port}/"
    print(f"Gallery Browser v{VERSION}")
    print(f"  root:    {config['root_dir']}")
    print(f"  config:  {CONFIG_PATH}")
    print(f"  cache:   {CACHE_DIR}")
    print(f"  ffmpeg:  {'available (video posters + image scaling)' if FFMPEG else 'not found (optional; video previews still work in-browser)'}")
    print(f"  open:    {url}")
    if args.debug:
        # tell the operator why stderr may get noisy (convention 11)
        print("  debug:   on (verbose [DBG] lines on stderr)")
    print("  stop with Ctrl+C")

    if args.open:
        # delay the browser so the first paint isn't a connection refusal
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    # -- phase 3: main execution loop ---------------------------------------
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")          # cooperative shutdown (convention 10)
    finally:
        httpd.server_close()   # release the socket regardless of exit path
    return 0


if __name__ == "__main__":
    sys.exit(main())
