import csv
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from farm.common import atomic_json
from farm.store import Store
from tools.build_all_scene_frame_report import build_report
from tools.survey_selection import select_scenes


class SceneReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        rows = [dict(scene_id=sid, scene="shots/shared", start=1, end=10,
                     first_key=1, last_key=12, keys_before_start=0, keys_after_end=1,
                     expressions=0, reference_nodes=0, playback={}, animation_range={})
                for sid in ("left", "right")]
        atomic_json(self.root / "data/scene_range_audit.json", {"results": rows})
        atomic_json(self.root / "data/camera_key_audit.json", {
            "results": [dict(scene_id=r["scene_id"], camera_keys=[]) for r in rows]})

    def test_project_previews_and_optional_notes_are_isolated(self):
        state = {"projects": {}, "scenes": {}, "jobs": {}}
        for sid in ("left", "right"):
            state["projects"][sid] = {"path": sid}
            state["scenes"][sid] = {"project_id": sid, "name": "shots/shared"}
            folder = self.root / sid / "movies"
            folder.mkdir(parents=True)
            (folder / f"shared_{sid}.avi").touch()
        with patch.object(Store, "read", return_value=state), patch("subprocess.run") as probe:
            probe.return_value.stdout = "10"
            with build_report(self.root).open(encoding="utf-8-sig") as handle:
                before = list(csv.DictReader(handle))
            atomic_json(self.root / "data/scene_review_notes.json", {
                "left": {"assessment": "reviewed", "visual_tail_estimate": "9"}})
            with build_report(self.root).open(encoding="utf-8-sig") as handle:
                left, right = csv.DictReader(handle)
        self.assertEqual(left["existing_preview"], "shared_left.avi")
        self.assertEqual(right["existing_preview"], "shared_right.avi")
        self.assertEqual(left["assessment"], "reviewed")
        self.assertEqual(left["visual_tail_estimate"], "9")
        self.assertEqual(before[1], right)
        self.assertEqual(right["visual_tail_estimate"], "")

    def test_ambiguous_names_require_id(self):
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            select_scenes(self.root, argv=["--scene", "shared"])
        items, frames = select_scenes(self.root, sample_frames=True,
                                      argv=["--scene", "left", "--frame", "-2", "--frame", "11"])
        self.assertEqual([r["scene_id"] for r in items], ["left"])
        self.assertEqual(frames, [-2, 11])
