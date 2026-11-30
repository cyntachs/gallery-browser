#!/usr/bin/env python3
"""Gallery Browser — launcher (gallery_browser.py)

Program : Gallery Browser (Tailwind edition) — portable gallery file browser
Author  : cyntachs
Summary : Thin launcher; the implementation lives in the src/ package.
Requires: Python 3.12+ (standard library only, no installs required)

The whole folder stays portable: copy it anywhere and run

    python3 gallery_browser.py --root /path/to/your/media --open

Config (config.json) and cache (cache/) are created in this same folder.
"""

import os
import sys

# make src/ importable regardless of the current working directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.main import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
