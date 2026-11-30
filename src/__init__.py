"""Gallery Browser (Tailwind edition) — a portable gallery file browser.

Program : Gallery Browser (Tailwind edition) — portable gallery file browser
Author  : cyntachs
Summary : Package marker + Python version gate (3.12+ required).
Requires: Python 3.12+ (standard library only)

Package layout
  config.py      constants, config.json handling, root/path safety
  ctime.py       best-effort file creation time (birth time) detection
  log.py         centralized, tagged logging (stderr; no debug prints)
  scan.py        recursive gallery scan with on-disk cache
  thumbnails.py  ffmpeg-based poster/thumbnail generation (optional)
  preview.py     composite 2x2 folder-preview images (optional: ffmpeg)
  httpd.py       HTTP server: routing, streaming, web UI assets
  main.py        command-line entry point
  webui/         the web UI (index.html, tailwind.css, js/*.js ES modules)

The Python server is standard library only — the folder is portable once
the UI stylesheet has been built with Tailwind CSS (npm install && npm run
build; the compiled src/webui/tailwind.css is served as a static file).
"""

import sys as _sys

# Convention 4: report a missing language version at startup, with a
# distinct exit code (5) so scripts can tell it apart from other failures.
if _sys.version_info < (3, 12):
    _sys.stderr.write(
        "[Error]: Gallery Browser requires Python 3.12 or newer "
        "(found %s)\n" % _sys.version.split()[0])
    _sys.exit(5)
