"""Access to the shared code in ../../IQViz (no GUI is loaded)."""

import sys
from pathlib import Path

_DIR = Path(__file__).resolve().parents[2] / "IQViz"
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

import cat  # noqa: E402,F401
import iq_viewer  # noqa: E402,F401
