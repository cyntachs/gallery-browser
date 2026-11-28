"""Command-line entry point: parse args, load config, serve."""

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
    root_real,
    save_config,
    set_root,
    set_value,
)
from .httpd import Handler, QuietThreadingHTTPServer
from .scan import prescan
from .thumbnails import FFMPEG


def main():
    parser = argparse.ArgumentParser(
        description="Portable gallery file browser (Python stdlib only).")
    parser.add_argument("--root", help="root directory the browser is locked to")
    parser.add_argument("--port", type=int, help="TCP port to listen on")
    parser.add_argument("--host", help="interface to bind (127.0.0.1 or 0.0.0.0)")
    parser.add_argument("--open", action="store_true",
                        help="open the web UI in a browser on start")
    args = parser.parse_args()

    load_config()
    if args.root:
        if not os.path.isdir(args.root):
            parser.error(f"--root directory does not exist: {args.root}")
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
    prescan(root_real())

    config = get_config()
    try:
        port = int(config["port"])
    except (TypeError, ValueError):
        # a corrupted config.json must not take the server down at startup
        print(f"warning: invalid port in config.json, using {DEFAULTS['port']}",
              file=sys.stderr)
        port = int(DEFAULTS["port"])
    host = config["host"]
    httpd = QuietThreadingHTTPServer((host, port), Handler)
    url = f"http://{host if host != '0.0.0.0' else '127.0.0.1'}:{port}/"
    print(f"Gallery Browser v{VERSION}")
    print(f"  root:    {config['root_dir']}")
    print(f"  config:  {CONFIG_PATH}")
    print(f"  cache:   {CACHE_DIR}")
    print(f"  ffmpeg:  {'available (video posters + image scaling)' if FFMPEG else 'not found (optional; video previews still work in-browser)'}")
    print(f"  open:    {url}")
    print("  stop with Ctrl+C")

    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
        httpd.server_close()


if __name__ == "__main__":
    main()
