"""Allow running the package directly: ``python3 -m src --root ...``.

Program : Gallery Browser (Tailwind edition) — portable gallery file browser
Author  : cyntachs
Summary : ``python -m src`` entry point (delegates to main.main()).
Requires: Python 3.12+ (standard library only)
"""

import sys

from .main import main

if __name__ == "__main__":
    sys.exit(main())
