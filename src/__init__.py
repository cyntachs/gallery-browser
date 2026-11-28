"""Gallery Browser (Tailwind edition) — a portable gallery file browser.

Package layout
  config.py      constants, config.json handling, root/path safety
  ctime.py       best-effort file creation time (birth time) detection
  scan.py        recursive gallery scan with on-disk cache
  thumbnails.py  ffmpeg-based poster/thumbnail generation (optional)
  httpd.py       HTTP server: routing, streaming, web UI assets
  main.py        command-line entry point
  webui/         the web UI (index.html, tailwind.css, js/*.js ES modules)

The Python server is standard library only — the folder is portable once
the UI stylesheet has been built with Tailwind CSS (npm install && npm run
build; the compiled src/webui/tailwind.css is served as a static file).
"""
