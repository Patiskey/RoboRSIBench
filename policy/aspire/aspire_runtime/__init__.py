"""Load the pinned ASPIRE package from the read-only policy snapshot."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "upstream/src"
if not (SOURCE / "cap_harness/api.py").is_file():
    raise ImportError("Missing pinned ASPIRE submodule at policy/aspire/upstream")
sys.path.insert(0, str(SOURCE))
import cap_harness

if Path(cap_harness.__file__).resolve().parent != SOURCE / "cap_harness":
    raise ImportError(
        "A different cap_harness was loaded before the pinned ASPIRE package"
    )
