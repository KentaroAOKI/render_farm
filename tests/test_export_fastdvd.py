import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import export_fastdvd as dvd


class FastDVDInputs(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = dict(start=1, end=3, step=2, fps=24, format="exr", cameras=["A", "B"])
        self.data = dict(verified=True, job=dict(settings=self.settings), frames={}, ocio_png=[])
        for cam in ["B", "A"]:
            for n in [3, 1]:
                for layer in ["BG", "defaultRenderLayer"]:
                    base = f"raw/{cam}/{'masterLayer' if layer == 'defaultRenderLayer' else layer}"
                    name = f"shot_{cam}_beauty.{n:06d}"
                    src = f"{base}/beauty/{name}.exr"
                    file = {"pass": "beauty", "width": 64, "height": 64, "path": src, "sha256": "source"}
                    self.data["frames"][src] = dict(layer=layer, camera=cam, frame=n, files=[file])
                    if layer == "defaultRenderLayer":
                        self.data["ocio_png"].append(dict(camera=cam, frame=n, source=src,
                            path=f"{base}/OCIO_PNG/{name}.png", width=64, height=64, sha256="display"))

    def outputs(self):
        with patch.object(dvd, "read_json", return_value=self.data):
            return list(dvd.sequences(self.root))

    def test_ocio_camera_order_and_hash(self):
        outputs = self.outputs()
        self.assertEqual(len(outputs), 2)
        for i, (dest, fps, frames) in enumerate(outputs):
            cam = "AB"[i]
            self.assertEqual(dest.name, f"g0{i+1}_defaultRenderLayer_{cam}_fastdvd.mov")
            self.assertEqual(fps, 24)
            self.assertEqual([f["frame"] for f in frames], [1, 3])
            self.assertTrue(all(f["sha256"] == "display" and f["camera"] == cam for f in frames))

    def test_missing_or_mismatched_png(self):
        png = self.data["ocio_png"].pop()
        with self.assertRaisesRegex(ValueError, "OCIO PNG"):
            self.outputs()
        self.data["ocio_png"].append(dict(png, camera="B"))
        with self.assertRaisesRegex(ValueError, "OCIO PNG"):
            self.outputs()

    def test_legacy_png_all_layers(self):
        self.settings["format"] = "png"
        self.data["ocio_png"] = []
        for record in self.data["frames"].values():
            file = record["files"][0]
            file["path"] = file["path"].replace(".exr", ".png")
        self.assertEqual(len(self.outputs()), 4)

    def test_mov_from_selected_names(self):
        from PySide6.QtGui import QImage
        dest, fps, frames = self.outputs()[0]
        dest.parent.mkdir()
        image = QImage(64, 64, QImage.Format_RGB888)
        image.fill(0)
        for frame in frames:
            self.assertTrue(image.save(str(self.root / Path(frame["path"]).name)))
        dvd.write_mov(self.root, dest, self.root, frames, fps, {"ffmpeg": str(dvd.ROOT / "bin/ffmpeg.exe")})
        self.assertTrue(dest.is_file())


if __name__ == "__main__":
    unittest.main()
