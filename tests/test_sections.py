import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from farm.common import atomic_json, read_json
from farm.store import Store, OwnershipLostError


class SplitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Store(self.root)
        self.db.worker_status("PC", state="idle", pid=1)
        with self.db.transaction() as state:
            state["jobs"]["job"] = dict(id="job", state="claimed", token="first",
                                        owner="PC", control=None, revision=1, scene_id="scene",
                                        completed=0, total=4, events=[])
            state["jobs"]["old"] = dict(id="old", state="deleted")

    def test_pulses_do_not_touch_shared_lock_or_manifest(self):
        original = self.db.path.read_bytes()
        with patch.object(self.db, "_lock", side_effect=AssertionError("unexpected lock")):
            self.db.heartbeat("job", "first", state="rendering", completed=3, loading_seconds=12)
            self.db.heartbeat("job", "first")
            self.db.worker_status("PC", state="working", job="job")
            self.db.report_wait("PC")
            self.assertTrue(self.db.read()["workers"]["PC"]["lock_wait"])
            self.db.heartbeat("job", "first")
        self.assertEqual(self.db.path.read_bytes(), original)
        state = Store(self.root).read()
        self.assertNotIn("lock_wait", state["workers"]["PC"])
        self.assertEqual(state["jobs"]["job"]["completed"], 3)
        self.db.action("job", "stop", 1)
        self.assertEqual(self.db.heartbeat("job", "first"), "pause")
        self.db.finish("job", "first", "paused")
        job = self.db.read()["jobs"]["job"]
        self.assertEqual((job["completed"], job["loading_seconds"]), (3, 12))
        self.assertFalse(list((self.root / "data/progress").glob("*.json")))

    def test_stale_writer_cannot_overwrite_new_attempt(self):
        old = self.db.read()["jobs"]["job"]
        with self.db.transaction() as state:
            state["jobs"]["job"].update(token="next", completed=1)
        atomic_json(self.db.sections.progress_path(old), dict(completed=4))
        with self.assertRaises(OwnershipLostError):
            self.db.heartbeat("job", "first", completed=4)
        self.assertEqual(self.db.queue()["job"]["completed"], 1)

    def test_cache_reuses_unchanged_sections_and_isolation(self):
        self.db.read()["jobs"]["old"]["state"] = "broken"
        with patch("farm.sections.read_json", wraps=read_json) as reads:
            self.assertEqual(self.db.read()["jobs"]["old"]["state"], "deleted")
            self.assertFalse(any("sections" in c.args[0].parts for c in reads.call_args_list))
        old = read_json(self.db.path)["sections"]
        Store(self.root).event("job", "changed")
        new = read_json(self.db.path)["sections"]
        self.assertEqual([k for k in new if old[k] != new[k]], ["queue"])
        self.assertEqual(self.db.queue()["job"]["events"][0]["message"], "changed")
        self.assertNotIn("old", self.db.queue())

    def test_failed_manifest_write_keeps_previous_state(self):
        original = self.db.read()
        def crash(path, value):
            if path == self.db.path:
                raise OSError("interrupted")
            atomic_json(path, value)
        with patch("farm.sections.atomic_json", side_effect=crash), self.assertRaises(OSError):
            self.db.finish("job", "first", "complete")
        self.assertEqual(Store(self.root).read(), original)
        self.db.finish("job", "first", "complete")
        self.assertNotIn("job", self.db.queue())
        self.assertEqual(self.db.read()["jobs"]["job"]["state"], "complete")

    def test_read_retries_when_old_reference_replaced(self):
        reader = Store(self.root)
        def replace(path, *args):
            if path.name.startswith("queue_") and not getattr(replace, "done", False):
                replace.done = True
                self.db.event("job", "committed")
            return read_json(path, *args)
        with patch("farm.sections.read_json", side_effect=replace):
            self.assertEqual(reader.read()["jobs"]["job"]["events"][0]["message"], "committed")

    def test_lock_retry_never_replays_mutation(self):
        from farm.common import FileLock
        original = FileLock.__enter__
        waits = []
        def enter(lock):
            if not waits:
                raise TimeoutError()
            return original(lock)
        self.db.on_wait = lambda: waits.append(1) or True
        with patch.object(FileLock, "__enter__", enter):
            self.db.event("job", "only once")
        self.assertEqual(len(self.db.read()["jobs"]["job"]["events"]), 1)
        self.assertEqual(waits, [1])

    def test_legacy_state_requires_stopped_workers_and_roundtrips(self):
        root = self.root / "legacy"
        path = root / "data/state.json"
        saved = self.db.read()
        atomic_json(path, saved)
        legacy = Store(root)
        with self.assertRaises(RuntimeError):
            legacy.migrate()
        saved["workers"]["PC"]["state"] = "stopped"
        saved["jobs"]["job"].update(state="paused", token=None)
        saved["project_history"] = {"old": {"name": "previous"}}
        atomic_json(path, saved)
        self.assertTrue(legacy.migrate())
        self.assertFalse(legacy.migrate())
        self.assertEqual(Store(root).read(), saved)
