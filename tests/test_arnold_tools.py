import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from arnold_tools import require_oiiotool
from farm.common import SUPPORTED


class ArnoldToolsTests(unittest.TestCase):
    def test_custom_installation_precedes_matching_and_other_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            maya = root / "Autodesk" / ("Maya" + SUPPORTED[0])
            custom = root / "custom"
            with patch.dict(os.environ, {"ProgramFiles": str(root), "MAYA_LOCATION": str(maya),
                                         "MTOA_LOCATION": str(custom)}):
                for base in [maya.parent / "Arnold" / ("maya" + SUPPORTED[-1]),
                             maya.parent / "Arnold" / maya.name, custom]:
                    tool = base / "bin/oiiotool.exe"
                    tool.parent.mkdir(parents=True)
                    tool.touch()
                    self.assertEqual(require_oiiotool(), tool)

    def test_path_fallback_and_no_installation(self):
        with patch.dict(os.environ, {"MAYA_LOCATION": "unconfigured"}, clear=True), \
                patch("arnold_tools.shutil.which", return_value="tools/oiiotool.exe") as lookup:
            self.assertEqual(require_oiiotool(), Path("tools/oiiotool.exe"))
            lookup.return_value = None
            with self.assertRaises(unittest.SkipTest):
                require_oiiotool()
