"""Pytest configuration and environment initialization for Vaani Tracker test suite."""

import os
from pathlib import Path
import sys

# On Windows virtualenvs (e.g. Python 3.14), explicitly point Tcl/Tk to the base installation
# so repeated Tk() interpreter teardowns across the test suite never hit tcl_findLibrary errors.
if os.name == "nt":
    _tcl_root = Path(sys.base_prefix) / "tcl"
    if not os.environ.get("TCL_LIBRARY") and (_tcl_root / "tcl8.6").is_dir():
        os.environ["TCL_LIBRARY"] = str(_tcl_root / "tcl8.6")
    if not os.environ.get("TK_LIBRARY") and (_tcl_root / "tk8.6").is_dir():
        os.environ["TK_LIBRARY"] = str(_tcl_root / "tk8.6")

# On Windows, expand MSVC and UCRT maximum stdio file descriptors from default 512 to 2048
# to prevent descriptor exhaustion during comprehensive automated test execution.
if os.name == "nt":
    try:
        import ctypes
        ctypes.cdll.msvcrt._setmaxstdio(2048)
    except Exception:
        pass
    try:
        import ctypes
        ctypes.cdll.ucrtbase._setmaxstdio(2048)
    except Exception:
        pass
