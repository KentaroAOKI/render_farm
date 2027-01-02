"""Offline HTML previews and a captioned H.264 reel of published result videos."""
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import quote
from fractions import Fraction

from .common import FileLock, atomic_json, command_flags, digest, inside, read_json, runtime_env, sha256, worker_dir
from .process import terminate_owned
from .display_color import display_processor, convert_sequence
from .results import scene_name, vacant, readable

STATUS = {'unrendered': '未レンダリング', 'updated': '更新あり', 'queued': 'キュー投入済み', 'pending': '待機',
          'held': '保留', 'paused': '停止中', 'claimed': '取得済み', 'opening': '読み込み中', 'rendering': 'レンダリング中',
          'validating': '検証中', 'postprocessing': '後処理中', 'publishing': '公開中', 'restarting': '再起動中',
          'waiting_io': '接続待機', 'complete': '完了', 'failed': '失敗', 'error': 'エラー', 'missing': '元ファイルなし'}


def natural(value):
    return tuple((1, int(part)) if part.isdigit() else (0, part.casefold())
                 for part in re.split(r'(\d+)', str(value)))


def result_folder(video):
    path = Path(video['original'])
    return path.parts[0] if len(path.parts) > 1 else video['name']


def publication_times(state):
    published = {}
    for job in state.get('jobs', {}).values():
        if job.get('publication') and job.get('state') == 'complete':
            folder = Path(job['publication']).name.casefold()
            published[folder] = max(published.get(folder, 0), job.get('updated') or 0)
    return published


def publication_order(folder, published):
    match = re.fullmatch(r'(.+)_(\d{8}_\d{6})(?:_(\d+))?', folder)
    base, stamp, serial = match.groups() if match else (folder, '', None)
    # A deleted original can be republished under the undated name.
    # Editing or copying files later must not change the publication order.
    if not stamp and folder.casefold() in published:
        stamp = time.strftime('%Y%m%d_%H%M%S', time.localtime(published[folder.casefold()]))
    return base.casefold(), (stamp, int(serial or 1), folder)


def latest_reel(state, videos):
    """Select one publication per scene, keeping every camera from that publication."""
    published = publication_times(state)
    winners = {}
    for folder in {result_folder(v) for v in videos}:
        key, rank = publication_order(folder, published)
        if key not in winners or rank > winners[key]:
            winners[key] = rank
    selected = {rank[-1] for rank in winners.values()}
    return [v for v in videos if result_folder(v) in selected]


def external_identity(state, folder):
    job = next((j for j in state['jobs'].values() if j.get('publication')
                and Path(j['publication']).parts[:2] == ('results', folder)), None)
    if job:
        return job['scene_id'], scene_name(state, job)
    matches = [sid for sid, scene in state['scenes'].items()
               if not scene.get('superseded') and scene_name(state, {'scene_id': sid, 'name': scene['name']}) == folder]
    return (matches[0], folder) if len(matches) == 1 else ('external:' + folder, folder)


def file_stamp(stat):
    return [stat.st_size, stat.st_mtime_ns, getattr(stat, 'st_birthtime_ns', stat.st_ctime_ns)]


class InputChecks:
    """Keep hashes of previously read files, independently of dashboard history."""
    def __init__(self, root, guard):
        self.guard = guard
        self.path = root / 'data/results_dashboard_hashes.json'
        try:
            saved = read_json(self.path, {})
        except (OSError, ValueError):
            saved = {}
        self.saved = saved if isinstance(saved, dict) else {}
        self.checked = {}
        self.stamps = {}

    def checksum(self, path):
        self.guard()
        key = str(path)
        stamp = self.stamps.get(path)
        if stamp is None:
            stamp = file_stamp(path.stat())
        entry = self.checked.get(key, self.saved.get(key))
        if not (isinstance(entry, list) and len(entry) == 2 and entry[0] == stamp
                and isinstance(entry[1], str) and re.fullmatch('[0-9a-f]{64}', entry[1])):
            value = sha256(path, lambda _: self.guard())
            if file_stamp(path.stat()) != stamp:
                raise ValueError('読み込み中にファイルが変更されました: ' + key)
            entry = [stamp, value]
        self.checked[key] = entry
        return entry[1]

    def finish(self):
        # One listing per input directory instead of re-reading every frame over SMB.
        groups = {}
        for name, (stamp, _) in self.checked.items():
            path = Path(name)
            groups.setdefault(path.parent, {})[path.name] = stamp
        for parent, pending in groups.items():
            self.guard()
            with os.scandir(parent) as entries:
                for item in entries:
                    self.guard()
                    if item.name in pending and file_stamp(item.stat()) != pending.pop(item.name):
                        raise ValueError('作成中に原本が変更されました: ' + item.path)
            if pending:
                raise ValueError('作成中に原本が削除されました: ' + str(parent / next(iter(pending))))
        atomic_json(self.path, self.checked)


def collect_results(store, sequence_fps='24', checks=None):
    guard = checks.guard if checks else lambda: None
    checksum = checks.checksum if checks else sha256
    state = store.read()
    videos, previews = [], {}
    published, preview_ranks = publication_times(state), {}
    excluded = []
    known_files = set()
    image_hashes = {}
    views = {}
    cameras = {}
    identities = {}
    layered = set()
    master_frames = {}
    legacy_packed = set()
    def identity(folder):
        if folder not in identities:
            identities[folder] = external_identity(state, folder)
        return identities[folder]
    root = store.root / 'results'
    # Never descend into archived reels and their full-size OCIO sequences.
    manifests, movies, images_found = [], [], []
    def scan(directory):
        guard()
        with os.scandir(directory) as entries:
            for entry in entries:
                guard()
                if entry.name.casefold() == 'dashboard' or entry.is_symlink() or getattr(entry, 'is_junction', lambda: False)():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    scan(Path(entry.path))
                    continue
                path = Path(entry.path)
                if entry.name.lower() == 'manifest.json':
                    manifests.append(path)
                    continue
                if path.suffix.lower() in {'.png', '.exr'}:
                    images_found.append(path)
                elif path.suffix.lower() in {'.mkv', '.mp4', '.mov', '.avi', '.webm', '.m4v'}:
                    movies.append(path)
                else:
                    continue
                if checks:
                    checks.stamps[path] = file_stamp(entry.stat())
    if root.exists():
        scan(root)
    def indexed(parent, relative):
        # Only use the fast path for exact files from the non-link traversal.
        path = parent / relative
        return path if checks and path.is_relative_to(parent) and path in checks.stamps else inside(parent, relative)
    for path in sorted(manifests):
        guard()
        if 'dashboard' in path.relative_to(store.root / 'results').parts:
            continue
        manifest = read_json(path, {})
        foreign = manifest.get('video')
        check = manifest.get('verification', {})
        if (manifest.get('verified') is not False and isinstance(foreign, dict)
                and foreign.get('path') and foreign.get('sha256') and check.get('lossless_rgb_hash_match') is True):
            folder = path.relative_to(store.root / 'results').parts[0]
            sid, name = identity(folder)
            video = inside(path.parent, foreign['path'])
            known_files.add(str(video).casefold())
            if not video.is_file():
                continue
            cameras[video] = foreign.get('camera') or manifest.get('camera')
            videos.append({'scene_id': sid, 'name': name, 'path': video, 'sha256': foreign['sha256'],
                           'external': True, 'source_frames': manifest.get('frame_count', check.get('decoded_frames', 0)),
                           'owner': manifest.get('published_by', '—'),
                           'label': name + ' / 外部レンダリング結果',
                           'original': video.relative_to(store.root / 'results').as_posix()})
            continue
        if not manifest.get('verified'):
            if manifest.get('verified') is False or manifest.get('job') or manifest.get('job_id') or check:
                excluded.append(path.parent.resolve())
            continue
        folder = path.relative_to(root).parts[0]
        for png in manifest.get('ocio_png', []):
            guard()
            image = indexed(path.parent, png['path'])
            image_hashes[str(image).casefold()] = png['sha256']
            cameras[image] = png.get('camera')
        for packed in manifest.get('multiLayer', []):
            guard()
            legacy_packed.add(indexed(path.parent, packed['path']))
        # Older publications stored packed layer.R/G/B channels under masterLayer.
        # Only exclude these named-channel EXRs, never a real RGB master render.
        for packed in manifest.get('masterLayer') or []:
            guard()
            if not isinstance(packed, dict) or not packed.get('path'):
                continue
            channels = set(packed.get('channels') or [])
            if (Path(packed['path']).suffix.lower() == '.exr'
                    and not {'R', 'G', 'B'} <= channels
                    and (packed.get('layers') or any(c.endswith('.R') for c in channels))):
                legacy_packed.add(indexed(path.parent, packed['path']))
        job = state['jobs'].get(manifest.get('job_id') or manifest.get('job', {}).get('id'))
        if not job and manifest.get('frames'):
            sid, name = identity(folder)
            job = {'scene_id': sid, 'name': name}
        if not job:
            continue
        sid = job['scene_id']
        name = scene_name(state, job)
        identities[folder] = (sid, name)
        pairs = set()
        rank = publication_order(folder, published)[1]
        for frame in sorted(manifest.get('frames', {}).values(), key=lambda f: f['frame']):
            guard()
            beauty = next((f for f in frame['files'] if f.get('pass') == 'beauty'), None)
            if beauty:
                parts = Path(beauty['path']).parts
                if len(parts) == 5 and parts[0].lower() == 'raw':
                    layered.add(folder)
                    if parts[2].lower() != 'masterlayer':
                        continue
                image = indexed(path.parent, beauty['path'])
                image_hashes[str(image).casefold()] = beauty['sha256']
                if frame.get('maya_view'):
                    views[image] = frame['maya_view']
                if frame.get('camera') and frame.get('layer'):
                    cameras[image] = frame['camera']
                    pairs.add((frame['layer'], frame['camera']))
            if beauty and rank > preview_ranks.get(sid, ()) and image.is_file():
                preview_ranks[sid] = rank
                previews[sid] = {'path': image, 'sha256': beauty['sha256'], 'maya_view': views.get(image)}
        # The standalone FastDVDnet exporter numbers sorted layer/camera pairs.
        for index, (layer, camera) in enumerate(sorted(pairs), 1):
            stem = f"g{index:02d}_{readable(layer)}_{readable(camera.split('|')[-1])}_fastdvd"
            cameras[path.parent / 'processed_FastDVDnet' / (stem + '.mov')] = camera
            cameras[path.parent / 'raw_FastDVDnet' / stem] = camera
        post = manifest.get('post', {})
        groups = manifest.get('groups') or post.get('groups', [])
        job_cameras = manifest.get('job', job).get('settings', {}).get('cameras', [])
        files = manifest.get('files', []) + post.get('files', [])
        for file in files:
            if Path(file['path']).suffix.lower() not in {'.mkv', '.mp4', '.mov', '.avi'}:
                continue
            video = inside(path.parent, file['path'])
            group = re.fullmatch(r'g(\d+)', video.parent.name)
            if group and 1 <= int(group[1]) <= len(groups):
                cameras[video] = groups[int(group[1]) - 1].get('camera')
            elif len(groups) == 1:
                cameras[video] = groups[0].get('camera')
            elif len(job_cameras) == 1:
                cameras[video] = job_cameras[0]
            known_files.add(str(video).casefold())
            if not video.is_file():
                continue
            videos.append({'scene_id': sid, 'name': name, 'path': video, 'sha256': file['sha256'],
                           'label': name + ' / ' + str(Path(file['path']).parent),
                           'original': video.relative_to(store.root / 'results').as_posix()})
    # External videos need no queue entry or Maya scene. Managed videos retain
    # their recorded hashes; never rediscover them using a new hash on failure.
    for candidate in sorted(movies):
        guard()
        relative = candidate.relative_to(root)
        if relative.parts[0] == 'dashboard' or relative.parts[0] in layered:
            continue
        video = inside(root, relative)
        if str(video).casefold() in known_files or any(video.is_relative_to(p) for p in excluded):
            continue
        folder = relative.parts[0] if len(relative.parts) > 1 else candidate.stem
        sid, name = identity(folder)
        videos.append({'scene_id': sid, 'name': name, 'path': video, 'sha256': checksum(video),
                       'label': name + ' / 外部動画 / ' + relative.as_posix(), 'original': relative.as_posix(),
                       'external': True})
    sequences = {}
    for candidate in sorted(images_found):
        guard()
        relative = candidate.relative_to(root)
        if relative.parts[0] == 'dashboard':
            continue
        folder = relative.parts[0] if len(relative.parts) > 1 else candidate.stem
        sid, _ = identity(folder)
        if len(relative.parts) == 6 and relative.parts[1].lower() == 'raw':
            camera, layer, channel = relative.parts[2:5]
            if layer.lower() != 'masterlayer':
                layered.add(folder)
                continue
            priority = {('ocio_png', '.png'): 3, ('beauty', '.exr'): 2,
                        ('beauty', '.png'): 1}.get((channel.lower(), candidate.suffix.lower()))
            match = re.search(r'(-?\d+)\.(png|exr)$', candidate.name, re.I)
            if not priority or not match or candidate in legacy_packed:
                continue
            if str(candidate).casefold() not in image_hashes:
                candidate = indexed(root, relative)
            if any(candidate.is_relative_to(p) for p in excluded):
                continue
            frames = master_frames.setdefault((folder, camera), {})
            number = int(match[1])
            if number in frames and priority == frames[number][0]:
                raise ValueError('masterLayerのフレーム番号が重複しています: ' + str(candidate))
            if number not in frames or priority > frames[number][0]:
                frames[number] = (priority, candidate)
            continue
        image = indexed(root, relative)
        if any(image.is_relative_to(p) for p in excluded):
            continue
        match = re.fullmatch(r'(.*?)(-?\d+)(\.(?:png|exr))', candidate.name, re.I)
        if not match:
            continue
        key = (sid, folder, image.parent, match[1], match[3].lower())
        sequences.setdefault(key, []).append((int(match[2]), image))
    for (folder, camera), frames in master_frames.items():
        # Old flat publications can contain a packed EXR under masterLayer.
        if (folder not in layered and all(p.suffix.lower() == '.exr' and str(p).casefold() not in image_hashes
                                          for rank, p in frames.values())
                and any(k[1] == folder and k[2] == root / folder / 'raw' for k in sequences)):
            continue
        layered.add(folder)
        sid, _ = identity(folder)
        parent = root / folder / 'raw' / camera / 'masterLayer'
        sequences[(sid, folder, parent, 'masterLayer/beauty', '')] = [
            (n, p) for n, (_, p) in frames.items()]
        for _, p in frames.values():
            cameras[p] = cameras.get(p) or camera
    videos = [v for v in videos if Path(v['original']).parts[0] not in layered]
    movie_folders = {Path(v['original']).parts[0] for v in videos}
    sequences = {k: v for k, v in sequences.items()
                 if k[1] not in movie_folders and (k[1] not in layered or not k[4])}
    beauty_scenes = {key[0] for key in sequences if 'beauty' in (str(key[2]) + '/' + key[3]).casefold()}
    for (sid, folder, parent, prefix, extension), images in sequences.items():
        if sid in beauty_scenes and 'beauty' not in (str(parent) + '/' + prefix).casefold():
            continue
        images.sort(key=lambda item: item[0])
        if len({frame for frame, _ in images}) != len(images):
            raise ValueError('連番のフレーム番号が重複しています: ' + str(parent))
        options = read_json(root / folder / 'sequence.json', {})
        fps = str(options.get('fps', sequence_fps))
        if Fraction(fps) <= 0:
            raise ValueError('連番FPSは正の数にしてください: ' + folder)
        files = [{'path': path, 'frame': frame,
                  'sha256': image_hashes[str(path).casefold()] if str(path).casefold() in image_hashes else checksum(path)}
                 for frame, path in images]
        first = files[0]
        exr_views = [views.get(f['path']) for f in files if f['path'].suffix.lower() == '.exr']
        view = exr_views[0] if exr_views else None
        if any(v != view for v in exr_views):
            raise ValueError('連番内でMayaの表示設定が異なります: ' + str(parent))
        _, name = identity(folder)
        videos.append({'scene_id': sid, 'name': name, 'path': first['path'], 'sha256': first['sha256'],
                       'sequence': files, 'fps': fps, 'external': True,
                       'maya_view': view,
                       'label': name + ' / 連番 ' + prefix + extension + ' / ' + str(len(files)) + '枚 / ' + fps + 'fps',
                       'original': first['path'].relative_to(root).as_posix()})
    videos.sort(key=lambda v: (natural(v['name']), natural(v['original'])))
    for video in videos:
        source = video['path']
        camera = cameras.get(source) or cameras.get(source.parent)
        video['camera'] = camera.rsplit('|', 1)[-1] if isinstance(camera, str) else ''
    return state, videos, previews


def page(state, cards, videos, media_prefix):
    esc = html.escape
    def url(path):
        return quote(path, safe='/')
    articles = []
    for card in sorted(cards, key=lambda item: natural(item['name'])):
        sid = card['id']
        clips = [v for v in videos if v['scene_id'] == sid]
        thumbnail = (f'<img loading="lazy" src="{url(media_prefix + card["thumbnail"])}" alt="{esc(card["name"])}">'
                     if card.get('thumbnail') else '<div class="placeholder">サムネイルなし</div>')
        media = ''.join(f'<details><summary>{esc(v["label"])}</summary><video controls preload="none" '
                        f'src="{url(media_prefix + v["browser"])}"></video><p><a href="{url(v["original"])}">原本</a></p></details>' for v in clips)
        articles.append(f'<article>{thumbnail}<div class="body"><h2>{esc(card["name"])}</h2><p>{esc(card["status"])} '
                        f' · {card["completed"]}/{card["total"]} フレーム · 動画 {len(clips)}件</p>'
                        f'<p>{esc(card["owner"])}</p>{media}</div></article>')
    reel = (f'<video controls preload="metadata" src="{url(media_prefix + "combined.mp4")}"></video>'
            f'<p><a href="{url(media_prefix + "combined.mp4")}">連結動画を開く</a></p>' if videos else '<p>公開済みの動画はまだありません。</p>')
    return ('<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Maya レンダー結果</title><style>*{box-sizing:border-box}body{margin:0;background:#0c1016;color:#edf3fb;'
            'font:14px system-ui,"Yu Gothic UI",sans-serif}header,.reel{padding:20px}h1{font-size:24px}h2{font-size:18px}'
            'main{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:16px;padding:20px}'
            'article,.reel{background:#151b24;border:1px solid #293445;border-radius:12px;overflow:hidden}'
            '.reel{margin:20px}.body{padding:14px}img,.placeholder{width:100%;aspect-ratio:16/9;object-fit:contain;background:#05080c}'
            '.placeholder{display:grid;place-items:center;color:#91a0b4}video{display:block;width:100%;max-width:1280px;background:#000}'
            'a{color:#79bfff}summary{cursor:pointer;padding:12px 0;overflow-wrap:anywhere}p{color:#91a0b4}</style></head><body>'
            f'<header><h1>Maya レンダー結果</h1><p>シーン {len(cards)}件 · 公開動画 {len(videos)}件 · '
            f'作成 {time.strftime("%Y-%m-%d %H:%M:%S")}（作成時点の状態）</p></header>'
            f'<section class="reel"><h2>各シーンの最新映像 — 結果フォルダ名・カメラ名付き</h2>{reel}</section>'
            '<main>' + ''.join(articles) + '</main></body></html>')


def sort_saved_dashboard(store):
    """Apply display-name order to an existing page without re-encoding media."""
    with FileLock(store.root / 'data/results_dashboard.lock', timeout=0):
        path = store.root / 'results/dashboard.html'
        document = path.read_text(encoding='utf-8')
        main = re.search(r'<main>(.*?)</main>', document, re.S)
        if not main:
            raise ValueError('結果HTMLのシーン一覧が見つかりません')
        cards = re.findall(r'<article>.*?</article>', main[1], re.S)
        if ''.join(cards) != main[1]:
            raise ValueError('結果HTMLの形式が一致しません')
        def key(card):
            title = re.search(r'<h2>(.*?)</h2>', card, re.S)
            if not title:
                raise ValueError('シーン名が見つかりません')
            return natural(html.unescape(title[1]))
        updated = document[:main.start(1)] + ''.join(sorted(cards, key=key)) + document[main.end(1):]
        temporary = path.with_name('.dashboard.html.tmp')
        temporary.write_text(updated, encoding='utf-8')
        temporary.replace(path)
        return len(cards)


def previous_clips(results):
    """Only trust the publication linked by the last successfully replaced HTML."""
    try:
        html_text = (results / 'dashboard.html').read_text(encoding='utf-8')
        match = re.search(r'src="dashboard/(\d{8}_\d{6}(?:_\d+)*)/combined\.mp4"', html_text)
        if not match:
            return {}
        folder = inside(results, 'dashboard/' + match[1])
        manifest = read_json(folder / 'manifest.json', {})
        if manifest.get('verified') is not True:
            return {}
        hashes = {f['path']: f['sha256'] for f in manifest['files']}
        return {v['reuse_key']: (folder, v, hashes) for v in manifest['videos'] if v.get('reuse_key')}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return {}


def interrupted_clips(root):
    """Read only completed MP4/JPEG pairs left by interrupted builds."""
    clips = {}
    for journal in sorted((root / 'workers').glob('*/dashboard/*/clips.jsonl')):
        try:
            folder = inside(root, journal.parent.relative_to(root) / 'output')
            if not folder.is_dir():
                continue
            with journal.open(encoding='utf-8') as stream:
                for line in stream:
                    try:
                        clip = json.loads(line)
                        clips[clip['reuse_key']] = (folder, clip, clip['hashes'])
                    except (ValueError, KeyError, TypeError):
                        continue
        except (OSError, ValueError):
            continue
    return clips


def record_clip(work, video, hashes):
    names = (video['browser'], video['thumbnail'])
    record = {key: video[key] for key in ('reuse_key', 'browser', 'thumbnail', 'original', 'caption')}
    record['hashes'] = {name: hashes[name] for name in names}
    with (work / 'clips.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')


def clip_key(video, tools_key, filters, encoding, thumb_filter, config):
    sources = [(s.get('frame'), Path(s['path']).suffix.lower(), s['sha256'])
               for s in video.get('sequence', [video])]
    ocio_key = None
    if any(ext == '.exr' for _, ext, _ in sources):
        processor, profile = display_processor(video.get('maya_view'), config)
        ocio_key = (profile, processor.getCacheID() if processor is not None else None)
    return digest([1, tools_key, filters, encoding, thumb_filter, video['caption'], video.get('fps'),
                   video['original'], sources, ocio_key])


def copy_clip(previous, output, browser, thumbnail, verified):
    if not previous:
        return False
    folder, clip, hashes = previous
    try:
        for key, dest, ext in [('browser', browser, 'mp4'), ('thumbnail', thumbnail, 'jpg')]:
            name = clip[key]
            if not re.fullmatch(r'\d+\.' + ext, name):
                return False
            source = inside(folder, name)
            if source.is_file():
                shutil.copyfile(source, output / dest)
                if sha256(output / dest) == hashes[name]:
                    continue
            return False
        for key, dest in [('browser', browser), ('thumbnail', thumbnail)]:
            verified[dest] = hashes[clip[key]]
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def build_dashboard(store, config, progress=None, cancelled=None):
    def report(phase, completed=0, total=0):
        atomic_json(store.root / 'data/results_dashboard_progress.json',
                    {'phase': phase, 'completed': completed, 'total': total, 'updated': time.time()})
        if progress:
            progress({'phase': phase, 'completed': completed, 'total': total})
    def guard():
        if cancelled and cancelled():
            raise InterruptedError('HTML・連結動画の作成を停止しました')
    ffmpeg = config.get('ffmpeg', '')
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise ValueError('FFmpegがありません。設定画面のFFmpegパスを確認してください')
    with FileLock(store.root / 'data/results_dashboard.lock', timeout=0):
        report('resultsの配置を確認中')
        checks = InputChecks(store.root, guard)
        state, videos, previews = collect_results(store, config.get('sequence_fps', '24'), checks)
        guard()
        previous = interrupted_clips(store.root)
        previous.update(previous_clips(store.root / 'results'))
        copied_hashes = {}
        reused = 0
        stamp = time.strftime('%Y%m%d_%H%M%S')
        work = inside(store.root, vacant(store.root, worker_dir(store.root).relative_to(store.root).as_posix() + '/dashboard/' + stamp))
        output = work / 'output'
        output.mkdir(parents=True)
        log_path = work / 'ffmpeg.log'
        def command(args):
            guard()
            with log_path.open('ab') as log:
                proc = subprocess.Popen([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', *args], cwd=output,
                                        env=runtime_env(store.root, work), stdout=log, stderr=log, **command_flags())
                try:
                    while proc.poll() is None:
                        guard()
                        time.sleep(.2)
                    if proc.returncode:
                        raise RuntimeError('FFmpeg処理に失敗しました。ログ: ' + str(log_path))
                finally:
                    # FFmpeg is a single process. Windows may reject attaching
                    # a short-lived thumbnail process to a new Job Object.
                    terminate_owned(proc)
        def write_list(paths):
            listing = output / 'sequence.txt'
            listing.write_text(''.join("file '" + p.as_posix().replace("'", "'\\''") + "'\n"
                                       for p in paths), encoding='utf-8')
            return listing

        def display_pngs(paths, item, group):
            processor, profile = display_processor(item.get('maya_view'), config)
            folder = output / 'OCIO_PNG' / group
            folder.mkdir(parents=True)
            targets = [folder / p.with_suffix('.png').name for p in paths]
            convert_sequence(ffmpeg, write_list(paths), targets, processor, log_path, guard)
            item['display_conversion'] = {**profile, 'source': 'scene' if item.get('maya_view') else 'default'}
            item['png_folder'] = folder.relative_to(output).as_posix()
            return targets

        if videos:
            font = next((p for p in (Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts' / name
                                    for name in ('meiryo.ttc', 'YuGothM.ttc', 'msgothic.ttc')) if p.is_file()), None)
            if not font:
                raise ValueError('日本語テロップ用フォント（メイリオ等）が見つかりません')
            shutil.copyfile(font, output / 'font.ttc')
            tools_key = (sha256(output / 'font.ttc'), sha256(ffmpeg))
        encoding = ['-c:v', 'libx264', '-preset', 'slow', '-crf', '16', '-pix_fmt', 'yuv444p', '-movflags', '+faststart']
        thumb_filter = 'scale=640:-2'
        for index, video in enumerate(videos, 1):
            report('動画変換・テロップ追加: ' + video['name'], index - 1, len(videos))
            guard()
            for source in video.get('sequence', [video]):
                if checks.checksum(source['path']) != source['sha256']:
                    raise ValueError('入力画像・動画のハッシュが一致しません: ' + str(source['path']))
            caption = result_folder(video) + ' / ' + (video['camera'] or 'カメラ不明')
            video['caption'] = caption
            browser = str(index).zfill(4) + '.mp4'
            thumbnail = str(index).zfill(4) + '.jpg'
            filters = ('scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,'
                       'setsar=1,fps=24,drawtext=fontfile=font.ttc:textfile=caption.txt:expansion=none:'
                       'fontsize=36:fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=12:x=24:y=24')
            key = clip_key(video, tools_key, filters, encoding, thumb_filter, config)
            video.update(browser=browser, thumbnail=thumbnail, reuse_key=key)
            if key in previous:
                report('前回の動画とサムネイルをコピー中: ' + video['name'], index - 1, len(videos))
                if copy_clip(previous[key], output, browser, thumbnail, copied_hashes):
                    record_clip(work, video, copied_hashes)
                    reused += 1
                    continue
                # A missing or damaged pair must never block a fresh encode.
                for name in (browser, thumbnail):
                    (output / name).unlink(missing_ok=True)
            (output / 'caption.txt').write_text(caption, encoding='utf-8')
            inputs = ['-i', str(video['path'])]
            if video.get('sequence'):
                paths = [f['path'] for f in video['sequence']]
                exrs = [p for p in paths if p.suffix.lower() == '.exr']
                if exrs:
                    report('Maya表示色に変換中: ' + video['name'], index - 1, len(videos))
                    converted = dict(zip(exrs, display_pngs(exrs, video, f'{index:04d}'), strict=True))
                    paths = [converted.get(p, p) for p in paths]
                write_list(paths)
                inputs = ['-r', video['fps'], '-f', 'concat', '-safe', '0', '-i', 'sequence.txt']
            command(['-n', *inputs, '-map', '0:v:0', '-an', '-vf', filters, *encoding, browser])
            command(['-n', '-i', browser, '-frames:v', '1', '-vf', thumb_filter, thumbnail])
            for name in (browser, thumbnail):
                copied_hashes[name] = sha256(output / name, lambda _: guard())
            record_clip(work, video, copied_hashes)
        reel = latest_reel(state, videos)
        if reel:
            report('各シーンの最新動画を連結中', len(videos), len(videos))
            (output / 'concat.txt').write_text(''.join("file '" + v['browser'] + "'\n" for v in reel), encoding='utf-8')
            command(['-n', '-f', 'concat', '-safe', '1', '-i', 'concat.txt', '-c', 'copy', '-movflags', '+faststart', 'combined.mp4'])
            report('連結動画を復号して検証中')
            command(['-i', 'combined.mp4', '-map', '0:v:0', '-f', 'null', '-'])
        cards = []
        # First camera of the reel publication. Keep history-only cards visible too.
        thumbnail_clips = {}
        for video in reel + videos:
            thumbnail_clips.setdefault(video['scene_id'], video)
        scenes = dict(state['scenes'])
        for video in videos:
            if video['scene_id'] not in scenes and video.get('external'):
                scenes[video['scene_id']] = {'id': video['scene_id'], 'name': video['name'],
                                             'state': '外部連番' if video.get('sequence') else '外部動画'}
        for job in state['jobs'].values():
            if job['scene_id'] not in scenes and any(v['scene_id'] == job['scene_id'] for v in videos):
                scenes[job['scene_id']] = {'id': job['scene_id'], 'name': job.get('name', 'scene'), 'state': '履歴'}
        for scene in sorted(scenes.values(), key=lambda s: natural(scene_name(state, {'scene_id': s['id'], 'name': s['name']}))):
            if scene.get('superseded'):
                continue
            sid = scene['id']
            jobs = [j for j in state['jobs'].values() if j['scene_id'] == sid and j['state'] != 'deleted']
            job = max(jobs, key=lambda j: j.get('created', 0)) if jobs else {}
            card = {'id': sid, 'name': scene_name(state, {'scene_id': sid, 'name': scene['name']}),
                    'status': scene.get('state', '不明') if scene.get('state') in {'updated', 'missing', 'error'} else job.get('state', scene.get('state', '不明')), 'completed': job.get('completed', 0),
                    'total': job.get('total', 0), 'owner': job.get('owner') or '—'}
            clip = thumbnail_clips.get(sid)
            card['status'] = STATUS.get(card['status'], card['status'])
            if clip:
                card['thumbnail'] = clip['thumbnail']
                if not jobs and clip.get('external'):
                    card['status'] = '外部連番' if clip.get('sequence') else '外部動画'
                    card['completed'] = card['total'] = int(clip.get('source_frames', 0))
                    card['owner'] = clip.get('owner', '—')
                if not jobs and clip.get('sequence'):
                    card['completed'] = card['total'] = len(clip['sequence'])
            elif sid in previews:
                image = previews[sid]
                report('サムネイルを作成中: ' + card['name'])
                if checks.checksum(image['path']) != image['sha256']:
                    raise ValueError('サムネイル原本のハッシュが一致しません')
                name = 'scene_' + str(len(cards) + 1).zfill(4) + '.jpg'
                source = image['path']
                if source.suffix.lower() == '.exr':
                    source = display_pngs([source], image, Path(name).stem)[0]
                command(['-n', '-i', str(source), '-frames:v', '1', '-vf', 'scale=640:-2', name])
                card['thumbnail'] = name
            cards.append(card)
        report('原本のサイズ・更新日時を確認中', len(videos), len(videos))
        checks.finish()
        for name in ('font.ttc', 'caption.txt', 'concat.txt', 'sequence.txt'):
            path = output / name
            if path.exists():
                path.unlink()
        relative = vacant(store.root, 'results/dashboard/' + stamp)
        prefix = relative.removeprefix('results/') + '/'
        document = page(state, cards, videos, prefix)
        atomic_json(output / 'manifest.json', {'verified': True, 'created': time.time(),
                    'combined_sources': [v['browser'] for v in reel], 'reused': reused,
                    'videos': [{**{k: str(v) for k, v in item.items() if k != 'sequence'},
                                **({'sequence': [{k: str(v) for k, v in source.items()} for source in item['sequence']]}
                                   if item.get('sequence') else {})} for item in videos],
                    'files': [{'path': p.name, 'sha256': copied_hashes.get(p.name) or sha256(p, lambda _: guard())}
                              for p in output.iterdir() if p.is_file()]})
        guard()
        destination = inside(store.root, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        output.rename(destination)
        temporary = store.root / 'results/.dashboard.html.tmp'
        temporary.write_text(document, encoding='utf-8')
        temporary.replace(store.root / 'results/dashboard.html')
        report('完了', len(videos), len(videos))
        return {'html': 'results/dashboard.html', 'media': relative, 'videos': len(videos),
                'scenes': len(cards), 'reused': reused}
