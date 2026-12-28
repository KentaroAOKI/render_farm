import sys
import subprocess
import unittest
import uuid
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.common import atomic_json, sha256, FileLock, read_json
from arnold_tools import require_oiiotool
from farm.store import Store
from farm.results_dashboard import collect_results, page, natural, build_dashboard, sort_saved_dashboard, latest_reel


class DashboardTests(unittest.TestCase):
    def test_legacy_packed_master_excluded_but_real_rgb_kept(self):
        base = self.store.root / 'results/shot157'
        paths = ['raw/cam/masterLayer/beauty/shot.000001.exr',
                 'raw/real/masterLayer/beauty/shot.000001.exr']
        for name in paths:
            p = base / name
            p.parent.mkdir(parents=True)
            p.write_bytes(b'fixture')
        atomic_json(base / 'manifest.json', {'verified': True, 'masterLayer': [
            {'path': paths[0], 'channels': ['Fog.R', 'Fog.G', 'Fog.B'], 'layers': ['Fog']},
            {'path': paths[1], 'channels': ['R', 'G', 'B', 'A']}]})
        clip, = collect_results(self.store)[1]
        self.assertEqual(clip['camera'], 'real')

    def test_resume_after_interrupted_conversion(self):
        from PySide6.QtGui import QImage
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        if not ffmpeg.is_file():
            self.skipTest('Requires farm FFmpeg')
        for folder in ['shot001', 'shot002']:
            target = self.store.root / 'results' / folder
            target.mkdir(parents=True)
            image = QImage(64, 64, QImage.Format_RGB888)
            image.fill(0)
            self.assertTrue(image.save(str(target / 'beauty.000001.png')))
        def interrupt(event):
            if event['phase'].endswith(': shot002'):
                raise InterruptedError()
        with self.assertRaises(InterruptedError):
            build_dashboard(self.store, {'ffmpeg': str(ffmpeg)}, progress=interrupt)
        result = build_dashboard(self.store, {'ffmpeg': str(ffmpeg)})
        self.assertEqual(result['reused'], 1)
        self.assertEqual(result['videos'], 2)
        self.assertTrue((self.store.root / result['media'] / 'combined.mp4').is_file())

    def test_input_checks_skip_unchanged_and_detect_edits(self):
        from farm.results_dashboard import InputChecks
        from unittest.mock import patch
        root = self.store.root
        source = root / 'results/shot001/beauty.000001.png'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'one')
        def run():
            checks = InputChecks(root, lambda: None)
            clip, = collect_results(self.store, checks=checks)[1]
            self.assertEqual(checks.checksum(source), clip['sha256'])
            return checks
        with patch('farm.results_dashboard.sha256', wraps=sha256) as hash_file:
            run().finish()
            self.assertEqual(hash_file.call_count, 1)
            run().finish()
            self.assertEqual(hash_file.call_count, 1)
            source.write_bytes(b'changed')
            checks = run()
            self.assertEqual(hash_file.call_count, 2)
            source.write_bytes(b'changed again')
            with self.assertRaises(ValueError):
                checks.finish()

    def test_cancel_during_scan(self):
        from farm.results_dashboard import InputChecks
        def stop():
            raise InterruptedError()
        (self.store.root / 'results').mkdir(exist_ok=True)
        with self.assertRaises(InterruptedError):
            collect_results(self.store, checks=InputChecks(self.store.root, stop))

    def setUp(self):
        self.store = Store(Path(__file__).parent / 'runtime' / ('dashboard_unit_' + uuid.uuid4().hex))

    def video(self, name, folder, job_id, late=False):
        base = self.store.root / 'results' / folder
        base.mkdir(parents=True)
        video = base / 'video.mkv'
        video.write_bytes(b'verified video')
        file = {'path': 'video.mkv', 'sha256': sha256(video)}
        job = {'id': job_id, 'scene_id': name, 'name': name}
        with self.store.transaction() as state:
            state['jobs'][job_id] = job
        atomic_json(base / 'manifest.json', {'verified': True, **({'job_id': job_id, 'files': [file]} if late
                    else {'job': job, 'post': {'files': [file]}})})

    def test_reel_versions_and_reused_plain_folder(self):
        import time
        folders = ['shot118', 'shot118_a', 'shot118_a_20240102_120000_2',
                   'shot118_a_20240102_120000_10', 'shot118_a_20240102_120000_10',
                   'shot134', 'shot134_20240103_090000', 'shot258_001', 'shot258_002']
        clips = [{'original': f'{folder}/camera{i}.mp4'} for i, folder in enumerate(folders)]
        state = {'jobs': {'new': {'publication': 'results/shot134', 'state': 'complete',
                                  'updated': time.mktime((2024, 1, 3, 10, 0, 0, 0, 0, -1))}}}
        self.assertEqual(latest_reel(state, clips), [clips[i] for i in (0, 3, 4, 5, 7, 8)])

    def test_latest_reel_keeps_history_and_captions(self):
        from PySide6.QtGui import QImage
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        if not ffmpeg.is_file():
            self.skipTest('Requires farm FFmpeg')
        for folder in ('shot039', 'shot039_20240101_090000', 'shot039_20240101_100000'):
            with self.store.transaction() as state:
                state['jobs'][folder] = {'id': folder, 'scene_id': 'shared', 'name': 'shot039',
                                         'state': 'complete', 'publication': 'results/' + folder, 'updated': 1}
            target = self.store.root / 'results' / folder / 'raw/shot039_CamShape/masterLayer/OCIO_PNG'
            target.mkdir(parents=True)
            image = QImage(64, 64, QImage.Format_RGB888)
            image.fill(0)
            self.assertTrue(image.save(str(target / 'beauty.000001.png')))
        result = build_dashboard(self.store, {'ffmpeg': str(ffmpeg)})
        output = self.store.root / result['media']
        manifest = read_json(output / 'manifest.json')
        self.assertEqual(len(manifest['videos']), 3)
        linked = [v['caption'] for v in manifest['videos'] if v['browser'] in manifest['combined_sources']]
        self.assertEqual(linked, ['shot039_20240101_100000 / shot039_CamShape'])
        html = (self.store.root / 'results/dashboard.html').read_text(encoding='utf-8')
        self.assertEqual(html.count('<article>'), 1)
        for video in manifest['videos']:
            self.assertIn('/' + video['browser'], html)
            self.assertEqual('/' + video['thumbnail'] in html, video['browser'] in manifest['combined_sources'])
        self.assertTrue((output / 'combined.mp4').is_file())

    def test_reuse_is_independent_and_recovers_from_damage(self):
        from PySide6.QtGui import QImage
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        if not ffmpeg.is_file():
            self.skipTest('Requires farm FFmpeg')
        root = self.store.root
        image = QImage(64, 64, QImage.Format_RGB888)
        image.fill(0)
        def add(folder):
            target = root / 'results' / folder / 'raw/cam/masterLayer/OCIO_PNG'
            target.mkdir(parents=True)
            self.assertTrue(image.save(str(target / 'beauty.000001.png')))
        def build(count):
            result = build_dashboard(self.store, {'ffmpeg': str(ffmpeg)})
            self.assertEqual(result['reused'], count)
            return root / result['media']
        add('shot002')
        first = build(0)
        add('shot001')
        second = build(1)
        for suffix in ['mp4', 'jpg']:
            old = first / ('0001.' + suffix)
            new = second / ('0002.' + suffix)
            self.assertFalse(old.samefile(new))
            self.assertEqual(sha256(old), sha256(new))
        first.rename(first.with_name('unavailable'))
        html = (root / 'results/dashboard.html').read_text(encoding='utf-8')
        self.assertNotIn('dashboard/' + first.name + '/', html)
        for name in ['0002.mp4', '0002.jpg', 'combined.mp4']:
            self.assertIn('dashboard/' + second.name + '/' + name, html)
            self.assertTrue((second / name).is_file())
        (second / '0001.jpg').write_bytes(b'broken')
        third = build(1)
        self.assertFalse(QImage(str(third / '0001.jpg')).isNull())

    def test_all_render_and_late_videos_natural_scene_order(self):
        self.video('shot10', 'shot10/processed', 'job10')
        self.video('shot2', 'shot2/processed', 'job2')
        self.video('shot2', 'shot2/postprocess/2026', 'job2', late=True)
        self.video('shot1', 'dashboard/excluded', 'job1')
        state, videos, _ = collect_results(self.store)
        self.assertEqual([v['name'] for v in videos], ['shot2', 'shot2', 'shot10'])

    def test_html_escaping_relative_media_and_offline_player(self):
        card = {'id': 'scene', 'name': '<script>日本語&', 'status': '<error>', 'completed': 1,
                'total': 2, 'owner': 'PC&', 'thumbnail': '日本語.jpg'}
        video = {'scene_id': 'scene', 'label': '<script>', 'browser': '0001.mp4', 'original': 'shot2/video.mkv'}
        document = page({}, [card], [video], 'dashboard/日時/')
        self.assertNotIn('<script>', document)
        self.assertIn('&lt;script&gt;', document)
        self.assertIn('combined.mp4', document)
        self.assertIn('controls preload="none"', document)
        self.assertNotIn('https://', document)

    def test_cards_sorted_by_display_name_even_if_input_is_unsorted(self):
        cards = [{'id': name, 'name': name, 'status': 'complete', 'completed': 1, 'total': 1, 'owner': 'PC'}
                 for name in ['shot10', 'shot049_a', 'shot2', 'shot049']]
        document = page({}, cards, [], 'dashboard/date/')
        expected = ['shot2', 'shot10', 'shot049', 'shot049_a']
        import re
        self.assertEqual(re.findall(r'<article>.*?<h2>([^<]*)</h2>', document), expected)
        path = self.store.root / 'results/dashboard.html'
        path.parent.mkdir(parents=True)
        path.write_text(document, encoding='utf-8')
        self.assertEqual(sort_saved_dashboard(self.store), 4)
        self.assertEqual(path.read_text(encoding='utf-8'), document)

    def test_duplicate_run_is_rejected(self):
        ffmpeg = self.store.root / 'dummy.exe'
        ffmpeg.write_bytes(b'dummy')
        with FileLock(self.store.root / 'data/results_dashboard.lock', timeout=0):
            with self.assertRaises(TimeoutError):
                build_dashboard(self.store, {'ffmpeg': str(ffmpeg)})

    def test_external_video_has_scene_folder_name_and_no_queue_entry(self):
        path = self.store.root / 'results/shot020 日本語/video.MP4'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'external movie')
        before = self.store.read()
        state, videos, _ = collect_results(self.store)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]['name'], 'shot020 日本語')
        self.assertTrue(videos[0]['external'])
        self.assertEqual(state, before)
        self.assertEqual(self.store.read(), before)

    def test_managed_and_dashboard_movies_are_not_rediscovered(self):
        self.video('shot2', 'shot2/processed', 'job2')
        (self.store.root / 'results/shot2/processed/video.mkv').write_bytes(b'changed')
        generated = self.store.root / 'results/dashboard/date/combined.mp4'
        generated.parent.mkdir(parents=True)
        generated.write_bytes(b'generated')
        _, videos, _ = collect_results(self.store)
        self.assertEqual(len(videos), 1)
        self.assertNotEqual(videos[0]['sha256'], sha256(videos[0]['path']))

    def test_deleted_manifest_video_allows_remaining_mov_or_sequence(self):
        self.video('shot039', 'shot039/processed', 'job39')
        base = self.store.root / 'results/shot039'
        (base / 'processed/video.mkv').unlink()
        mov = base / 'denoised.mov'
        mov.write_bytes(b'movie')
        frame = base / 'beauty.000001.png'
        frame.write_bytes(b'image')
        self.assertEqual([v['path'] for v in collect_results(self.store)[1]], [mov])
        mov.unlink()
        self.assertEqual([v['path'] for v in collect_results(self.store)[1]], [frame])

    def test_unverified_results_are_not_imported_as_external(self):
        path = self.store.root / 'results/incomplete/video.mp4'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'partial movie')
        atomic_json(path.parent / 'manifest.json', {'verified': False})
        self.assertEqual(collect_results(self.store)[1], [])

    def test_external_png_sequence_sorted_number_and_beauty_only(self):
        raw = self.store.root / 'results/shot020/raw'
        raw.mkdir(parents=True)
        master = raw / 'camera/masterLayer/beauty'
        master.mkdir(parents=True)
        (master / 'shot020_camera_beauty.000002.exr').write_bytes(b'multilayer')
        for name in ('beauty.000010.png', 'beauty.000002.png', 'diffuse.000002.png'):
            (raw / name).write_bytes(b'image')
        atomic_json(raw.parent / 'sequence.json', {'fps': '24000/1001'})
        _, videos, _ = collect_results(self.store)
        self.assertEqual(len(videos), 1)
        self.assertEqual([f['frame'] for f in videos[0]['sequence']], [2, 10])
        self.assertEqual(videos[0]['fps'], '24000/1001')

    def test_master_only_per_camera_and_publication(self):
        base = self.store.root / 'results/shot257'
        for path in ('processed/BG.mov', 'raw/A/BG/beauty/bg.000001.exr',
                     'raw/B/CH/beauty/ch.000001.png', 'raw/A/masterLayer/emission/e.000001.exr',
                     'raw/A/masterLayer/beauty/a.000001.exr', 'raw/A/masterLayer/OCIO_PNG/a.000001.png',
                     'raw/B/masterLayer/beauty/b.000001.exr'):
            file = base / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b'image')
        other = self.store.root / 'results/shot258/raw/cam/BG/beauty/bg.000001.png'
        other.parent.mkdir(parents=True)
        other.write_bytes(b'image')
        clips = collect_results(self.store)[1]
        self.assertEqual([(v['camera'], v['path'].suffix) for v in clips], [('A', '.png'), ('B', '.exr')])

    def test_master_partial_png_reel(self):
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        oiio = require_oiiotool()
        if not ffmpeg.is_file():
            self.skipTest('Requires FFmpeg')
        base = self.store.root / 'results/shot257/raw/cam/masterLayer'
        for name in ('beauty/b.000001.exr', 'beauty/b.000002.exr', 'OCIO_PNG/b.000001.png'):
            path = base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([str(oiio), '--pattern', 'constant:color=0.18,0.18,0.18',
                            '64x64', '3', '-o', str(path)], check=True)
        clip, = collect_results(self.store)[1]
        self.assertEqual([f['path'].suffix for f in clip['sequence']], ['.png', '.exr'])
        result = build_dashboard(self.store, {'ffmpeg': str(ffmpeg)})
        folder = self.store.root / result['media']
        self.assertEqual([p.name for p in (folder / 'OCIO_PNG/0001').glob('*.png')], ['b.000002.png'])
        self.assertTrue((folder / 'combined.mp4').is_file())

    def test_exr_maya_display_and_separate_png_sequence(self):
        ffmpeg = Path(__file__).resolve().parents[1] / 'bin/ffmpeg.exe'
        oiio = require_oiiotool()
        if not ffmpeg.is_file():
            self.skipTest('Requires farm FFmpeg')
        from PySide6.QtGui import QImage
        from farm.display_color import display_processor
        raw = self.store.root / 'results/shot134/raw/beauty'
        raw.mkdir(parents=True)
        for i in (30, 31):
            subprocess.run([str(oiio), '--pattern', 'constant:color=0.18,0.18,0.18', '64x64', '3',
                            '--fill:color=1.5,0.1,0.05', '64x32+0+0',
                            '-o', str(raw / f'shot134_Cam_beauty.{i:06d}.exr')], check=True)
        result = build_dashboard(self.store, {'ffmpeg': str(ffmpeg)})
        folder = self.store.root / result['media']
        pngs = sorted((folder / 'OCIO_PNG/0001').glob('*.png'))
        self.assertEqual(len(pngs), 2)
        processor, _ = display_processor(None, {})
        expected = [round(x * 255) for x in processor.applyRGB([1.5, 0.1, 0.05])]
        for png in pngs:
            image = QImage(str(png))
            self.assertEqual(image.pixelColor(8, 50).getRgb()[:3], (91, 91, 91))
            self.assertEqual(list(image.pixelColor(8, 8).getRgb()[:3]), expected)
        self.assertTrue((folder / 'combined.mp4').is_file())
        self.assertTrue((self.store.root / result['html']).is_file())
        self.assertEqual(len(collect_results(self.store)[1]), 1)
        self.assertFalse(list(raw.glob('*.png')))

    def test_exr_uses_recorded_maya_view(self):
        from farm.display_color import DEFAULT_VIEW, display_processor
        base = self.store.root / 'results/shot134'
        base.mkdir(parents=True)
        image = base / 'beauty.000030.exr'
        image.write_bytes(b'frame')
        job = {'id': 'job', 'scene_id': 'scene', 'name': 'shot134'}
        with self.store.transaction() as state:
            state['jobs']['job'] = job
        view = dict(DEFAULT_VIEW, viewName='Un-tone-mapped', cmEnabled=True)
        frame = {'frame': 30, 'maya_view': view, 'files': [
            {'pass': 'beauty', 'path': image.name, 'sha256': sha256(image)}]}
        atomic_json(base / 'manifest.json', {'verified': True, 'job': job, 'frames': {'one': frame}})
        video = collect_results(self.store)[1][0]
        self.assertEqual(video['maya_view'], view)
        processor, _ = display_processor(video['maya_view'], {})
        self.assertAlmostEqual(processor.applyRGB([.18] * 3)[0], .461, delta=.002)

    def test_existing_movie_prevents_duplicate_raw_sequence(self):
        root = self.store.root / 'results/shot020'
        root.mkdir(parents=True)
        (root / 'beauty.000001.exr').write_bytes(b'image')
        (root / 'video.mkv').write_bytes(b'movie')
        self.assertNotIn('sequence', collect_results(self.store)[1][0])

    def test_invalid_sequence_fps_is_rejected(self):
        root = self.store.root / 'results/shot020'
        root.mkdir(parents=True)
        (root / 'beauty.000001.exr').write_bytes(b'image')
        with self.assertRaises(ValueError):
            collect_results(self.store, sequence_fps='0')

    def test_managed_beauty_sequence_retains_original_verification_hash(self):
        base = self.store.root / 'results/shot020'
        image = base / 'raw/beauty.000001.png'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'verified')
        original = sha256(image)
        job = {'id': 'job', 'scene_id': 'scene', 'name': 'shot020', 'publication': 'results/shot020'}
        with self.store.transaction() as state:
            state['jobs']['job'] = job
        atomic_json(base / 'manifest.json', {'verified': True, 'job': job, 'frames': {'one': {
            'frame': 1, 'files': [{'pass': 'beauty', 'path': 'raw/beauty.000001.png', 'sha256': original}]}}})
        image.write_bytes(b'broken')
        _, videos, _ = collect_results(self.store)
        self.assertEqual(videos[0]['sequence'][0]['sha256'], original)
        self.assertNotEqual(original, sha256(image))

    def test_foreign_farm_manifest_uses_recorded_video_hash(self):
        base = self.store.root / 'results/shot007'
        (base / 'processed').mkdir(parents=True)
        movie = base / 'processed/video.mkv'
        movie.write_bytes(b'foreign verified video')
        expected = sha256(movie)
        atomic_json(base / 'manifest.json', {'schema_version': 1, 'cut': 'shot007', 'frame_count': 120,
                    'published_by': 'Other-PC', 'video': {'path': 'processed/video.mkv', 'sha256': expected},
                    'verification': {'lossless_rgb_hash_match': True, 'decoded_frames': 120}})
        with self.store.transaction() as state:
            state['scenes']['registered-scene'] = {'id': 'registered-scene', 'name': 'scenes/shot007/shot007'}
        movie.write_bytes(b'changed')
        state, videos, _ = collect_results(self.store)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]['sha256'], expected)
        self.assertEqual(videos[0]['scene_id'], 'registered-scene')
        self.assertEqual(videos[0]['source_frames'], 120)

    def test_unknown_external_metadata_does_not_exclude_images(self):
        base = self.store.root / 'results/shot007'
        base.mkdir(parents=True)
        (base / 'frame.000001.png').write_bytes(b'image')
        atomic_json(base / 'manifest.json', {'schema_version': 1, 'cut': 'shot007'})
        self.assertEqual(len(collect_results(self.store)[1]), 1)


if __name__ == '__main__':
    unittest.main()
