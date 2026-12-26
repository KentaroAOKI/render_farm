import sys
import subprocess
from unittest.mock import patch
import time
import unittest
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.store import Store
from farm.common import atomic_json, sha256, read_json, digest, FileLock
from farm.results import migrate_results, result_path
from farm.worker import publication
from farm.images import image_info


class ResultTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(__file__).parent / 'runtime' / ('results_' + uuid.uuid4().hex))
        self.job = {'id': 'job-id', 'name': 'scenes/c097/c097', 'scene_id': 'scene-id',
                    'scene_revision': 'revision', 'signature': 'signature', 'token': 'owner',
                    'state': 'publishing', 'revision': 0, 'settings': {
                        'layers': ['layer'], 'cameras': ['camera'], 'start': 1, 'end': 1, 'step': 1}}
        with self.store.transaction() as state:
            state['jobs'][self.job['id']] = self.job.copy()
            state['scenes']['scene-id'] = {'name': 'scenes/c097/c097', 'revision': 'revision'}

    def payload(self, base):
        image = base / 'raw/beauty.000001.png'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'verified payload')
        return {digest(('layer', 'camera', 1))[:24]: {'layer': 'layer', 'camera': 'camera', 'frame': 1,
                    'signature': 'signature', 'files': [{'path': 'raw/beauty.000001.png', 'sha256': sha256(image)}]}}

    def test_publication_rejects_changed_payload_after_copy(self):
        work = self.store.root / 'workers/test/jobs/job'
        frames = self.payload(work)
        atomic_json(work / 'frames.json', frames)
        (work / 'raw/beauty.000001.png').write_bytes(b'changed since render')
        with patch('farm.worker.sha256', wraps=sha256) as check:
            with self.assertRaises(ValueError):
                publication(self.store, self.job, work)
            check.assert_called_once()
            self.assertTrue(check.call_args.args[0].is_relative_to(self.store.root / 'staging'))
        self.assertFalse((self.store.root / 'results/c097').exists())

    def test_publication_hierarchy_and_duplicate_does_not_overwrite(self):
        work = self.store.root / 'workers/test/jobs/job'
        frames = self.payload(work)
        atomic_json(work / 'frames.json', frames)
        first = publication(self.store, self.job, work)
        self.assertEqual(first, 'results/c097')
        self.assertEqual(self.store.read()['jobs']['job-id']['completed'], 1)
        self.assertEqual(self.store.read()['jobs']['job-id']['total'], 1)
        path = 'raw/camera/layer/beauty/c097_camera_beauty.000001.png'
        manifest = read_json(self.store.root / first / 'manifest.json')
        self.assertEqual(next(iter(manifest['frames'].values()))['files'][0]['path'], path)
        self.assertEqual(read_json(work / 'frames.json'), frames)
        self.assertEqual(manifest["multiLayer"], [])
        with self.store.transaction() as state:
            state['jobs']['job-id'].update(state='publishing', token='owner')
        second = publication(self.store, self.job, work)
        self.assertNotEqual(first, second)
        self.assertTrue(second.startswith('results/c097_'))
        self.assertTrue((self.store.root / first / path).exists())
        self.assertTrue((self.store.root / second / path).exists())
        self.assertEqual(self.store.read()['scenes']['scene-id']['latest'], second)

    def test_multilayer_passes_and_camera_folders(self):
        oiio = Path('C:/Program Files/Autodesk/Arnold/maya2027/bin/oiiotool.exe')
        if not oiio.is_file():
            self.skipTest('Arnold oiiotool is not installed')
        work = self.store.root / 'workers/test/jobs/composite'
        (work / 'raw').mkdir(parents=True)
        atomic_json(work / 'request.json', {'oiiotool': str(oiio)})
        cameras = ['|a|shotShape', '|b|shotShape']
        self.job['settings'].update(layers=['front', 'back', 'defaultRenderLayer'], cameras=cameras)
        frames = {}
        for camera, extension in zip(cameras, ('png', 'exr')):
            for layer, color in [('front', '0.5,0,0,0.5'), ('back', '0,0,1,1'), ('defaultRenderLayer', '0,1,0,1')]:
                key = digest((layer, camera, 1))[:24]
                path = work / 'raw' / (key + '.' + extension)
                subprocess.run([str(oiio), '--pattern', 'constant:color=' + color, '4x4', '4',
                                '-o', str(path)], check=True)
                files = [{'path': 'raw/' + path.name, 'pass': name, **image_info(path, oiio)}
                         for name in ('beauty', 'emission', 'denoise_albedo')]
                frames[key] = dict(layer=layer, camera=camera, frame=1, signature='signature', files=files)
        atomic_json(work / 'frames.json', frames)
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        folder = self.store.root / publication(self.store, self.job, work, {'ffmpeg': str(ffmpeg)})
        manifest = read_json(folder / 'manifest.json')
        self.assertEqual(len(manifest['ocio_png']), 1)
        png = manifest['ocio_png'][0]
        self.assertEqual(png['camera'], cameras[1])
        self.assertIn('/masterLayer/OCIO_PNG/', png['path'])
        self.assertEqual(Path(png['path']).stem, Path(png['source']).stem)
        self.assertEqual(sha256(folder / png['path']), png['sha256'])
        self.assertNotIn('main', manifest)
        self.assertEqual(manifest['multiLayer'], [])
        self.assertFalse(list((folder / 'raw').glob('*/multiLayer')))
        self.assertEqual(len(list((folder / 'raw').iterdir())), 2)
        for record in manifest['frames'].values():
            for file in record['files']:
                path = folder / file['path']
                self.assertEqual(path.parent.name, file['pass'])
                self.assertEqual(path.parent.parent.name, 'masterLayer' if record['layer'] == 'defaultRenderLayer' else record['layer'])
                self.assertEqual(path.name, f"c097_{path.parents[2].name}_{file['pass']}.000001{path.suffix}")
                self.assertEqual(sha256(path), file['sha256'])

    def test_master_png_sequence_in_frame_order(self):
        from farm.display_color import publish_master_pngs
        from PySide6.QtGui import QImage
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        oiio = Path('C:/Program Files/Autodesk/Arnold/maya2027/bin/oiiotool.exe')
        if not (ffmpeg.is_file() and oiio.is_file()):
            self.skipTest('Requires Arnold and FFmpeg')
        folder = self.store.root / 'raw/cam/masterLayer/beauty'
        folder.mkdir(parents=True)
        frames = {}
        for n, color in [(33, '0,0,0'), (30, '0.18,0.18,0.18')]:
            path = folder / f'c157_cam_beauty.{n:06d}.exr'
            subprocess.run([str(oiio), '--pattern', 'constant:color=' + color, '8x8', '3',
                            '-o', str(path)], check=True)
            frames[n] = dict(layer='defaultRenderLayer', camera='cam', frame=n, files=[
                dict(path=path.relative_to(self.store.root).as_posix(), width=8, height=8, **{'pass': 'beauty'})])
        records = publish_master_pngs(self.store.root, frames, self.store.root,
                                      {'ffmpeg': str(ffmpeg)}, lambda: None)
        self.assertEqual([r['frame'] for r in records], [30, 33])
        for r, value in zip(records, (91, 0)):
            image = QImage(str(self.store.root / r['path']))
            self.assertEqual(image.pixelColor(2, 2).red(), value)
            self.assertTrue(r['path'].endswith(f"beauty.{r['frame']:06d}.png"))

    def legacy(self):
        old = 'results/scene-id/versions/version-id'
        base = self.store.root / old
        frames = self.payload(base)
        atomic_json(base / 'manifest.json', {'verified': True, 'job': self.job, 'frames': frames, 'post': {}})
        with self.store.transaction() as state:
            state['jobs']['job-id'].update(state='complete', publication=old)
            state['scenes']['scene-id']['latest'] = old
        return old, base

    def test_legacy_migration_verified_idempotent_updates_references(self):
        old, base = self.legacy()
        report = migrate_results(self.store)
        self.assertEqual(report, [{'old': old, 'new': 'results/c097'}])
        self.assertFalse(base.exists())
        self.assertFalse((self.store.root / 'results/scene-id').exists())
        self.assertTrue((self.store.root / 'results/c097/raw/beauty.000001.png').exists())
        self.assertEqual(self.store.read()['jobs']['job-id']['publication'], 'results/c097')
        self.assertEqual(migrate_results(self.store), [])

    def test_damaged_result_is_not_moved(self):
        old, base = self.legacy()
        (base / 'raw/beauty.000001.png').write_bytes(b'damaged')
        with self.assertRaises(ValueError):
            migrate_results(self.store)
        self.assertTrue(base.exists())
        self.assertEqual(self.store.read()['jobs']['job-id']['publication'], old)

    def test_recovers_rename_before_state_commit(self):
        old, base = self.legacy()
        atomic_json(self.store.root / 'data/results_migration.json', {'moves': {old: 'results/c097'}})
        base.rename(self.store.root / 'results/c097')
        migrate_results(self.store)
        self.assertEqual(self.store.read()['jobs']['job-id']['publication'], 'results/c097')

    def test_cached_worker_processed_directories_are_normalized(self):
        old, base = self.legacy()
        path = 'processed/' + 'a' * 32 + '/' + 'b' * 16 + '/video.mkv'
        video = base / path
        video.parent.mkdir(parents=True)
        video.write_bytes(b'verified video')
        manifest = read_json(base / 'manifest.json')
        manifest['post'] = {'files': [{'path': path, 'sha256': sha256(video)}]}
        atomic_json(base / 'manifest.json', manifest)
        migrate_results(self.store)
        published = self.store.root / 'results/c097'
        updated = read_json(published / 'manifest.json')
        file = updated['post']['files'][0]
        self.assertEqual(file['path'], 'processed/出力_01/video.mkv')
        self.assertEqual(sha256(published / file['path']), file['sha256'])
        self.assertFalse((published / 'processed' / ('a' * 32)).exists())

    def test_migration_waits_for_active_postprocessing_lease(self):
        old, base = self.legacy()
        with FileLock(self.store.root / 'data/late_post_job-id.lock', timeout=0):
            self.assertEqual(migrate_results(self.store), [])
            self.assertTrue(base.exists())
        self.assertEqual(len(migrate_results(self.store)), 1)

    def late_legacy(self):
        self.legacy()
        migrate_results(self.store)
        old = 'results/scene-id/postprocess/job-id/run-id'
        base = self.store.root / old
        folder = digest(('layer', '|camera|cameraShape'))[:16]
        video = base / folder / 'video.mkv'
        video.parent.mkdir(parents=True)
        video.write_bytes(b'verified video')
        atomic_json(base / 'manifest.json', {'verified': True, 'job_id': 'job-id', 'source': 'results/c097',
                    'groups': [{'layer': 'layer', 'camera': '|camera|cameraShape'}],
                    'files': [{'path': folder + '/video.mkv', 'sha256': sha256(video)}]})
        with self.store.transaction() as state:
            state['jobs']['job-id']['postprocess_runs'] = [{'id': 'run-id', 'state': 'complete',
                'publication': old, 'source': 'results/c097', 'created': 1700000000}]
        return old, base

    def test_late_video_migration_removes_all_id_directories(self):
        old, base = self.late_legacy()
        report = migrate_results(self.store)
        new = report[0]['new']
        self.assertTrue(new.startswith('results/c097/postprocess/2023'))
        manifest = read_json(self.store.root / new / 'manifest.json')
        file = manifest['files'][0]
        self.assertEqual(file['path'], '01_layer___camera_cameraShape/video.mkv')
        self.assertEqual(sha256(self.store.root / new / file['path']), file['sha256'])
        self.assertFalse((self.store.root / 'results/scene-id').exists())
        self.assertEqual(self.store.read()['jobs']['job-id']['postprocess_runs'][0]['publication'], new)
        self.assertEqual(migrate_results(self.store), [])

    def test_damaged_video_migration_preserves_old_path(self):
        old, base = self.late_legacy()
        next(base.rglob('video.mkv')).write_bytes(b'broken')
        with self.assertRaises(ValueError):
            migrate_results(self.store)
        self.assertTrue(base.exists())
        self.assertEqual(self.store.read()['jobs']['job-id']['postprocess_runs'][0]['publication'], old)

    def test_late_migration_recovers_move_before_state_save(self):
        old, base = self.late_legacy()
        target = 'results/c097/postprocess/recovered'
        (self.store.root / target).parent.mkdir(parents=True)
        atomic_json(self.store.root / 'data/results_migration.json', {'moves': {old: target}})
        base.rename(self.store.root / target)
        migrate_results(self.store)
        self.assertEqual(self.store.read()['jobs']['job-id']['postprocess_runs'][0]['publication'], target)


if __name__ == '__main__':
    unittest.main()
