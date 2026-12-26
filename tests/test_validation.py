from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from farm.common import atomic_json, digest, read_json, sha256
from farm.images import verify_file
from farm.maya_entry import RenderSession
from farm.metrics import display_metrics, progress_counts
from farm.worker import Supervisor, Watchdog, retry_permission


class ValidationTests(unittest.TestCase):
    def test_only_new_file_resets_deadline(self):
        now = [0]
        watch = Watchdog(1, clock=lambda: now[0])
        status = dict(state="validating", attempt="a")
        for i in range(20):
            status.update(validation_file=f"{i}.exr", validation_done=i)
            self.assertFalse(watch.expired(status))
            now[0] += 299
            status["updated"] = now[0]
            self.assertFalse(watch.expired(status))
        now[0] += 1
        self.assertTrue(watch.expired(status))

    def test_long_validation_allowed_but_opening_still_limited(self):
        supervisor = Supervisor.__new__(Supervisor)
        supervisor.store = Mock()
        supervisor.store.heartbeat.return_value = None
        supervisor.stopping = lambda: False
        supervisor.poll = 2
        job = dict(id="id", token="token", settings=dict(timeout_minutes=90))
        proc = Mock(pid=123)
        proc.poll.return_value = None
        def run(status):
            with patch("farm.worker.read_json", side_effect=[dict(attempt="a", **status),
                    dict(state="render_complete", attempt="a")]), patch("farm.worker.time.sleep"), \
                    patch("farm.worker.time.monotonic", side_effect=[0] + [3700] * 10):
                return supervisor.monitor(job, Path("."), proc, Mock(), "a", {})
        self.assertEqual(run(dict(state="validating", validation_file="pass.exr",
                                  validation_done=10)), ("complete", None))
        with self.assertRaisesRegex(RuntimeError, "60分"):
            run(dict(state="opening"))

    def test_stalled_file_names_target_and_stops_owned_process(self):
        supervisor = Supervisor.__new__(Supervisor)
        supervisor.store = Mock()
        supervisor.store.heartbeat.return_value = None
        supervisor.stopping = lambda: False
        supervisor.poll = 2
        job = dict(id="id", token="token", settings=dict(timeout_minutes=90))
        group = Mock()
        status = dict(state="validating", attempt="a", validation_file="raw/stall.exr", validation_done=3)
        with patch("farm.worker.read_json", return_value=status), patch("farm.worker.time.sleep"), \
                patch("farm.worker.Watchdog", return_value=Watchdog(1, clock=Mock(side_effect=[0, 0, 300]))):
            with self.assertRaisesRegex(RuntimeError, "raw/stall.exr"):
                supervisor.monitor(job, Path("."), Mock(pid=123, **{"poll.return_value": None}), group, "a", {})
        group.stop.assert_called_once()

    def test_retry_only_permission_denied(self):
        with patch("farm.worker.time.sleep") as sleep:
            op = Mock(side_effect=[PermissionError(), "ok"])
            self.assertEqual(retry_permission(op, "file"), "ok")
            sleep.assert_called_once_with(1)
            op = Mock(side_effect=PermissionError())
            with self.assertRaises(PermissionError):
                retry_permission(op)
            self.assertEqual(op.call_count, 4)
            with self.assertRaises(ValueError):
                retry_permission(Mock(side_effect=ValueError()))

    def test_single_hash_and_metadata_check(self):
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / "test.exr"
            image.write_bytes(b"test")
            file = dict(path=image.name, sha256=sha256(image), width=2, height=1, channels=["R"])
            with patch("farm.images.subprocess.run", return_value=Mock(returncode=0,
                    stdout="2 x 1, 1 channel, float\nchannel list: R\n", stderr="")), \
                    patch("farm.images.sha256", wraps=sha256) as hashed:
                verify_file(Path(folder), file, image)
                hashed.assert_called_once()
                for key, value in [("width", 3), ("sha256", "bad")]:
                    with self.assertRaises(ValueError):
                        verify_file(Path(folder), {**file, key: value}, image)

    def test_resume_file_progress_does_not_overwrite_render_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder) / "job"
            work.mkdir()
            session = RenderSession(dict(work=str(work), attempt="a", oiiotool=None,
                job=dict(signature="sig", settings=dict(layers=["L"], cameras=["C"],
                                                        start=1, end=1, step=1))))
            key = digest(session.units[0])[:24]
            files = [dict(path="raw/a"), dict(path="raw/b")]
            session.frames[key] = dict(signature="sig", layer="L", camera="C", frame=1, files=files)
            job = dict(state="validating", work="job", attempt="a", completed=1, total=1)
            counts = []
            def observe(*args):
                metrics = display_metrics(Path(folder), job)
                self.assertEqual(metrics["completed"], 1)
                counts.append(progress_counts(metrics))
            with patch("farm.images.verify_file", side_effect=observe):
                self.assertTrue(session.validate_checkpoints())
                self.assertEqual(counts, [(0, 2), (1, 2)])
                self.assertEqual(progress_counts(display_metrics(Path(folder), job)), (2, 2))
                atomic_json(work / "control.json", {"stop": True})
                self.assertFalse(session.validate_checkpoints())
                self.assertEqual(read_json(session.checkpoint_path), session.frames)
            atomic_json(work / "control.json", {"stop": False})
            self.assertTrue(session.validate_checkpoints())
            self.assertEqual(session.frames, {})
