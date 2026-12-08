#!/usr/bin/python3 -I
"""Claude Code hook: record which AI model (and effort) wrote which file. See mysys/provenance.py.
Never blocks a tool call: every error is swallowed and the exit code is always 0."""
import os
import sys
from pathlib import Path

MS = Path(os.environ.get("MY_SYSTEM", Path.home() / "My_System"))
sys.path.insert(0, str(MS / "lib"))
try:
    from mysys import provenance
    sys.exit(provenance.main())
except Exception:
    sys.exit(0)
