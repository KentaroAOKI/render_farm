"""Locate the image tool for integration tests without starting Maya."""
import os
from pathlib import Path
import shutil
import sys
import unittest

from farm.common import SUPPORTED


def require_oiiotool():
    candidates = []
    if os.environ.get("MTOA_LOCATION"):
        candidates.append(Path(os.environ["MTOA_LOCATION"]) / "bin/oiiotool.exe")
    # Prefer the Arnold installation matching the current Maya interpreter.
    maya = Path(os.environ.get("MAYA_LOCATION") or Path(sys.executable).parent.parent)
    if maya.name.lower().startswith("maya"):
        candidates.append(maya.parent / "Arnold" / maya.name / "bin/oiiotool.exe")
    if os.environ.get("ProgramFiles"):
        arnold = Path(os.environ["ProgramFiles"]) / "Autodesk" / "Arnold"
        candidates.extend(arnold / ("maya" + version) / "bin/oiiotool.exe"
                          for version in reversed(SUPPORTED))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    executable = shutil.which("oiiotool")
    if executable:
        return Path(executable)
    raise unittest.SkipTest("oiiotool not found in MTOA_LOCATION, Autodesk installations or PATH")
