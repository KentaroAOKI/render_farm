from __future__ import annotations

from contextlib import contextmanager
import copy
from pathlib import Path
import time
import uuid
import threading

from .sections import Sections, PROGRESS

from .common import FileLock, atomic_json, read_json, inside, digest

ACTIVE = {"claimed", "opening", "rendering", "validating", "postprocessing", "publishing", "restarting", "waiting_io"}
TERMINAL = {"complete", "failed", "deleted"}


def sync_deleted_job_scene(state, scene):
    """Reconcile the current revision only, without changing published results."""
    if scene.get("state") != "queued":
        return
    remaining = [j for j in state["jobs"].values()
                 if j["scene_id"] == scene["id"] and j["scene_revision"] == scene["revision"]
                 and j["state"] != "deleted"]
    if any(j["state"] not in TERMINAL for j in remaining):
        return
    scene["state"] = "complete" if any(j["state"] == "complete" for j in remaining) else "unrendered"


class OwnershipLostError(PermissionError):
    """A rejected ownership token, distinct from filesystem permission failures."""


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / "data/state.json"
        self.lockpath = self.root / "data/state.lock"
        self.sections = Sections(self.path)
        self.on_wait = None
        self._pulse_lock = threading.Lock()
        if not self.path.exists():
            with self._lock():
                if not self.path.exists():
                    self.sections.commit({"schema": 1, "farm_id": uuid.uuid4().hex, "revision": 0,
                        "settings": {"timeout_minutes": 90, "restart_limit": 3, "scan_seconds": 30},
                        "projects": {}, "scenes": {}, "jobs": {}, "workers": {}})

    @contextmanager
    def _lock(self):
        # Only retry acquisition, never replay a transaction that has already run.
        start = time.monotonic()
        while True:
            lock = FileLock(self.lockpath, timeout=60)
            try:
                lock.__enter__()
                break
            except TimeoutError:
                if self.on_wait is None or not self.on_wait():
                    raise
        acquired = time.monotonic()
        try:
            yield
        finally:
            lock.__exit__()
            released = time.monotonic()
            if released - start >= 5:
                # Diagnostics must never turn a successful commit into a failure.
                try:
                    import os
                    import socket
                    log = self.path.parent / ("state_lock_" + socket.gethostname() + ".log")
                    with log.open("a", encoding="utf8") as out:
                        out.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} "
                                  f"wait={acquired-start:.3f}s held={released-acquired:.3f}s\n")
                except OSError:
                    pass

    def _document(self):
        doc = read_json(self.path)
        if doc is None:
            raise FileNotFoundError(str(self.path))
        if doc.get("schema") not in (1, 2):
            raise ValueError("未対応または破損した状態ファイルです")
        return doc

    def migrate(self):
        with self._lock():
            state = self._document()
            if state["schema"] == 2:
                return False
            if any(j["state"] in ACTIVE for j in state["jobs"].values()) or any(
                    w.get("state") != "stopped" for w in state["workers"].values()):
                raise RuntimeError("全ワーカーを停止してから移行してください")
            for worker, record in state["workers"].items():
                path = self.sections.worker_path(worker)
                if path.exists() and read_json(path) != record:
                    raise RuntimeError(f"既存のPC稼働情報と一致しません: {worker}")
                atomic_json(path, record)
            self.sections.commit(state)
            return True

    def _snapshot(self, queue_only=False):
        for attempt in range(4):
            doc = self._document()
            if doc["schema"] == 1:
                return doc
            try:
                if queue_only:
                    return {"schema": 2, "jobs": self.sections.load(doc, "queue"), "workers": doc["meta"]["workers"]}
                return self.sections.live(self.sections.unpack(doc))
            except FileNotFoundError:
                if attempt == 3 or self._document() == doc:
                    raise

    def read(self):
        return self._snapshot()

    def queue(self):
        snapshot = self._snapshot(queue_only=True)
        jobs = copy.deepcopy(snapshot["jobs"])
        if snapshot["schema"] == 2:
            for job in jobs.values():
                self.sections.overlay(job)
        return jobs

    @contextmanager
    def transaction(self):
        with self._lock():
            doc = self._document()
            split = doc["schema"] == 2
            state = self.sections.live(self.sections.unpack(doc)) if split else doc
            before = copy.deepcopy(state)
            yield state
            if before == state:
                return
            state["revision"] += 1
            if not split:
                atomic_json(self.path, state)
                return
            # Pulses belong to their own writers. Fold final progress into a paused
            # or finished job but do not copy unrelated live data on every edit.
            base = self.sections.unpack(doc)
            for key in ("workers", "jobs"):
                for name, item in state[key].items():
                    if name in base[key] and item == before[key][name]:
                        state[key][name] = base[key][name]
            self.sections.commit(state, doc)
            # Token-scoped progress is obsolete only after the terminal commit.
            for jid, old in before["jobs"].items():
                if old.get("token") and state["jobs"].get(jid, {}).get("token") != old["token"]:
                    try:
                        self.sections.progress_path(old).unlink(missing_ok=True)
                    except (OSError, ValueError):
                        pass

    def add_project(self, path, version, name=None, extras=None):
        from .common import SUPPORTED
        path = Path(path).resolve()
        if version not in SUPPORTED or not path.is_dir():
            raise ValueError("Mayaバージョンまたはプロジェクトが不正です")
        if self.root == path or self.root.is_relative_to(path):
            raise ValueError("プロジェクト内にファーム自身を配置することはできません")
        pid = digest(str(path).casefold() + version)[:20]
        location = path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else str(path)
        with self.transaction() as s:
            # Registration is idempotent, including after a portable root has moved.
            for existing_id, existing in s["projects"].items():
                if existing["maya_version"] == version and self.project_path(existing) == path:
                    return existing_id
            for archived_id, archive in list(s.get("project_history", {}).items()):
                existing = archive["project"]
                if existing["maya_version"] == version and self.project_path(existing) == path:
                    s["projects"][archived_id] = existing
                    s["scenes"].update(archive["scenes"])
                    del s["project_history"][archived_id]
                    return archived_id
            s["projects"][pid] = {"id": pid, "name": name or path.name, "path": location,
                "maya_version": version, "extras": [str(Path(x).resolve()) for x in (extras or [])], "error": None}
        return pid

    def remove_project(self, pid, expected_project=None):
        """Unregister without deleting sources, snapshots, output, or job history."""
        with FileLock(self.root / "data" / ("scan_" + pid + ".lock"), timeout=0):
            with self.transaction() as s:
                project = s["projects"].get(pid)
                if project is None:
                    raise ValueError("このプロジェクトは既に登録解除されています。一覧を更新してください")
                if expected_project is not None and project != expected_project:
                    raise ValueError("プロジェクト情報が変更されました。一覧を更新してから登録解除してください")
                scenes = {sid: scene for sid, scene in s["scenes"].items() if scene["project_id"] == pid}
                jobs = [job for job in s["jobs"].values() if job["scene_id"] in scenes]
                if any(job["state"] in ACTIVE for job in jobs):
                    raise ValueError("実行中のジョブがあります。完了または停止を確認してから登録解除してください")
                now = time.time()
                canceled = 0
                for job in jobs:
                    if job["state"] in {"pending", "held", "paused"}:
                        job.update(state="deleted", updated=now, control=None, token=None,
                                   error="プロジェクトの登録解除により取り消しました")
                        job["revision"] += 1
                        job["events"].append({"time": now, "message": "プロジェクト登録解除"})
                        canceled += 1
                for scene in scenes.values():
                    if scene["state"] == "queued":
                        scene["state"] = "unrendered"
                s.setdefault("project_history", {})[pid] = {"project": project, "scenes": scenes, "removed": now}
                del s["projects"][pid]
                for sid in scenes:
                    del s["scenes"][sid]
                return {"project": project["name"], "scenes": len(scenes), "canceled_jobs": canceled}

    def project_path(self, project):
        p = Path(project["path"])
        return p.resolve() if p.is_absolute() else inside(self.root, p)

    def enqueue_record(self, scene_id, expected_revision, snapshot, settings, source=None, maya_version=None):
        from .common import SUPPORTED
        if maya_version is not None and maya_version not in SUPPORTED:
            raise ValueError("対応していないMayaバージョンです")
        with self.transaction() as s:
            scene = s["scenes"][scene_id]
            if scene.get("revision") != expected_revision or scene.get("state") in {"missing", "error"}:
                raise ValueError("シーンが更新されました。一覧を更新してください")
            settings = copy.deepcopy(settings)
            signature = digest([scene_id, expected_revision, settings, source, maya_version])
            for job in s["jobs"].values():
                if job["signature"] == signature and job["state"] not in TERMINAL:
                    return job["id"]
            # Existing IDs/workspaces remain unchanged. New IDs are short enough
            # to leave room for Maya/postprocessing paths on Windows UNC shares.
            jid = uuid.uuid4().hex[:16]
            while jid in s["jobs"]:
                jid = uuid.uuid4().hex[:16]
            plugin_versions = copy.deepcopy(scene["metadata"].get("plugins", {}))
            s["jobs"][jid] = {"id": jid, "name": scene["name"], "scene_id": scene_id,
                "scene_revision": expected_revision, "signature": signature, "snapshot": snapshot,
                "settings": settings, "maya_version": maya_version or scene["maya_version"],
                "maya_version_required": maya_version is not None,
                "scene_maya_version": scene["maya_version"],
                "plugins": {key: value for key, value in plugin_versions.items() if key != "mtoa"},
                "plugin_versions": plugin_versions, "state": "pending", "revision": 0,
                "order": max([j["order"] for j in s["jobs"].values()] or [0]) + 1,
                "created": time.time(), "updated": time.time(), "owner": None, "token": None,
                "completed": 0, "total": len(settings["layers"]) * len(settings["cameras"]) * len(range(settings["start"], settings["end"] + 1, settings["step"])),
                "restarts": {}, "error": None, "events": [], "control": None}
            if source:
                s["jobs"][jid].update(source=copy.deepcopy(source), source_mode="direct")
            scene["state"] = "queued"
        return jid

    def claim(self, worker, capabilities):
        package = read_json(self.root / "package_status.json")
        if package is not None and not package.get("ready"):
            raise RuntimeError("USB梱包が未完了または検証に失敗しています")
        with self.transaction() as s:
            for job in sorted(s["jobs"].values(), key=lambda j: (j["order"], j["created"])):
                if job["state"] != "pending":
                    continue
                # Once work has started, keep the same Maya version so validated
                # frames from different Maya releases cannot be mixed on resume.
                if job.get("maya_version_required", True) or job.get("started") or job.get("work"):
                    versions = [job["maya_version"]]
                else:
                    preferred = job.get("scene_maya_version", job["maya_version"])
                    versions = [preferred] + [v for v in sorted(capabilities, reverse=True) if v != preferred]
                # Plugin presence is required, but its version is informational.
                required = job.get("plugin_versions", job.get("plugins", {}))
                selected = None
                for version in versions:
                    caps = capabilities.get(version)
                    if caps is None:
                        continue
                    plugins = caps.get("plugins", {})
                    if "mtoa" not in plugins or any(key not in plugins for key in required):
                        continue
                    if job["settings"].get("device") == "GPU" and not caps.get("gpu"):
                        continue
                    if job["settings"].get("post", {}).get("fastdvdnet") and not caps.get("fastdvdnet"):
                        continue
                    if job["settings"].get("post", {}).get("video") and not caps.get("ffmpeg"):
                        continue
                    selected = version
                    break
                if selected is None:
                    continue
                scene = s["scenes"].get(job["scene_id"], {})
                if scene.get("revision") != job["scene_revision"] or scene.get("state") == "missing":
                    job.update(state="held", error="元シーンが更新されました")
                    continue
                job.update(state="claimed", owner=worker, token=uuid.uuid4().hex,
                           maya_version=selected,
                           started=time.time(), updated=time.time(), control=None)
                job["revision"] += 1
                return copy.deepcopy(job)
        return None

    def owned(self, jid, token):
        snapshot = self._snapshot(queue_only=True)
        job = snapshot["jobs"].get(jid)
        if not token or not job or job.get("token") != token or job["state"] not in ACTIVE:
            raise OwnershipLostError("ジョブの所有権が無効です")
        return self.sections.overlay(copy.deepcopy(job)) if snapshot["schema"] == 2 else job

    def heartbeat(self, jid, token, **values):
        if "state" in values and values["state"] not in ACTIVE:
            raise ValueError("非アクティブ状態にはfinishを使用してください")
        snapshot = self._snapshot(queue_only=True)
        if snapshot["schema"] == 2:
            job = snapshot["jobs"].get(jid)
            if not token or not job or job.get("token") != token or job["state"] not in ACTIVE:
                raise OwnershipLostError("ジョブの所有権が無効です")
            # A late write from an expired claim cannot overwrite its successor.
            # The keepalive thread never touches the progress file.
            if values:
                path = self.sections.progress_path(job)
                fields = read_json(path, {})
                fields.update({k: v for k, v in values.items() if k in PROGRESS}, updated=time.time())
                atomic_json(path, fields)
            worker = job.get("owner")
            if worker in snapshot["workers"]:
                self._pulse(worker, state="working", job=jid)
            return job.get("control")
        with self.transaction() as s:
            job = s["jobs"][jid]
            if not token or job.get("token") != token or job["state"] not in ACTIVE:
                raise OwnershipLostError("ジョブの所有権が無効です")
            job.update({k: v for k, v in values.items() if k in PROGRESS}, updated=time.time())
            if job.get("owner") in s["workers"]:
                s["workers"][job["owner"]].update(updated=time.time(), state="working", job=jid)
            return job.get("control")

    def finish(self, jid, token, state, error=None, publication=None):
        if state not in TERMINAL | {"paused", "held"}:
            raise ValueError(state)
        with self.transaction() as s:
            job = s["jobs"][jid]
            if not token or job.get("token") != token:
                raise OwnershipLostError("ジョブの所有権が無効です")
            if job.get("control") == "delete":
                state = "deleted"
            job.update(state=state, error=error, updated=time.time(), token=None, control=None)
            job["revision"] += 1
            if publication:
                job["publication"] = publication
            scene = s["scenes"].get(job["scene_id"])
            if scene and scene["revision"] == job["scene_revision"]:
                if state == "deleted":
                    sync_deleted_job_scene(s, scene)
                else:
                    scene["state"] = "complete" if state == "complete" else "unrendered"
                if publication:
                    scene["latest"] = publication

    def action(self, jid, action, expected_revision):
        with self.transaction() as s:
            job = s["jobs"][jid]
            if job["revision"] != expected_revision:
                raise ValueError("他の操作で変更されました。一覧を更新してください")
            if action in {"delete", "hold", "stop"}:
                if job["state"] in ACTIVE:
                    job["control"] = "delete" if action == "delete" else "pause"
                else:
                    job["state"] = "deleted" if action == "delete" else "held"
                    if action == "delete":
                        scene = s["scenes"].get(job["scene_id"])
                        if scene and scene["revision"] == job["scene_revision"]:
                            sync_deleted_job_scene(s, scene)
            elif action in {"resume", "retry"}:
                scene = s["scenes"].get(job["scene_id"], {})
                if scene.get("revision") != job["scene_revision"] or scene.get("state") in {"missing", "error"}:
                    raise ValueError("旧版ジョブです。最新版を投入してください")
                if job["state"] not in {"held", "paused", "failed"}:
                    raise ValueError("再開できる状態ではありません")
                job.update(state="pending", error=None, control=None)
                if action == "retry":
                    job["restarts"] = {}
            elif action in {"up", "down"}:
                pending = sorted((j for j in s["jobs"].values() if j["state"] in {"pending", "held", "paused"}), key=lambda j: j["order"])
                ids = [j["id"] for j in pending]
                if jid not in ids:
                    raise ValueError("待機中ジョブだけを並べ替えできます")
                index = ids.index(jid)
                other = index + (-1 if action == "up" else 1)
                if 0 <= other < len(pending):
                    job["order"], pending[other]["order"] = pending[other]["order"], job["order"]
                    pending[other]["revision"] += 1
            else:
                raise ValueError(action)
            job["revision"] += 1
            job["updated"] = time.time()

    def update_job_post(self, jid, options, expected_revision):
        """Edit only postprocessing; preserve the render signature/checkpoints."""
        if set(options) != {"video", "fastdvdnet"} or any(type(v) is not bool for v in options.values()):
            raise ValueError("後処理設定が不正です")
        with self.transaction() as s:
            job = s["jobs"][jid]
            if job["revision"] != expected_revision:
                raise ValueError("他の操作で変更されました。一覧を更新してください")
            if job["state"] not in {"pending", "held", "paused", "failed"}:
                raise ValueError("待機・保留・停止・エラーのジョブだけ変更できます。実行中は停止を確認してください")
            old = copy.deepcopy(job["settings"].get("post", {}))
            job["settings"]["post"] = dict(options)
            job["revision"] += 1
            job["updated"] = time.time()
            job["events"].append({"time": time.time(), "message": "後処理設定を変更", "before": old, "after": dict(options)})
            return copy.deepcopy(job)

    def update_job_timeout(self, jid, minutes, expected_revision):
        """Change an inactive job's frame watchdog without discarding checkpoints."""
        import math
        minutes = float(minutes)
        if not math.isfinite(minutes) or minutes <= 0:
            raise ValueError("タイムアウトは正数で指定してください")
        with self.transaction() as s:
            job = s["jobs"][jid]
            if job["revision"] != expected_revision:
                raise ValueError("他の操作で変更されました。一覧を更新してください")
            if job["state"] not in {"pending", "held", "paused", "failed"}:
                raise ValueError("待機・保留・停止・エラーのジョブだけ変更できます")
            before = job["settings"]["timeout_minutes"]
            job["settings"]["timeout_minutes"] = minutes
            now = time.time()
            job["revision"] += 1
            job["updated"] = now
            job["events"].append({"time": now, "message": "画像生成タイムアウトを変更", "before": before, "after": minutes})
            return copy.deepcopy(job)

    def update_job_range(self, jid, start, end, expected_revision):
        """Change the range of an untouched pending job without replacing its ID."""
        from .assets import stored_job_metadata, validate_settings
        with self.transaction() as s:
            job = s["jobs"][jid]
            if job["revision"] != expected_revision:
                raise ValueError("他の操作で変更されました。一覧を更新してください")
            if job["state"] != "pending" or job.get("completed") or job.get("started") or job.get("work"):
                raise ValueError("未開始の待機中ジョブだけ範囲を変更できます")
            scene = s["scenes"][job["scene_id"]]
            if scene["revision"] != job["scene_revision"]:
                raise ValueError("旧版ジョブです。最新版を投入してください")
            before = {key: job["settings"].get(key) for key in ("start", "end", "range_source")}
            settings = validate_settings({**job["settings"], "start": start, "end": end,
                                          "range_source": "manual"}, stored_job_metadata(scene))
            job["settings"] = settings
            job["total"] = (len(settings["layers"]) * len(settings["cameras"])
                            * len(range(settings["start"], settings["end"] + 1, settings["step"])))
            job["signature"] = digest([job["scene_id"], job["scene_revision"], settings,
                                       job.get("source"), job.get("maya_version") if job.get("maya_version_required") else None])
            now = time.time()
            job["revision"] += 1
            job["updated"] = now
            job["events"].append({"time": now, "message": "レンダリング範囲を変更", "before": before,
                                  "after": {key: settings[key] for key in ("start", "end", "range_source")}})
            return copy.deepcopy(job)

    def event(self, jid, message):
        with self.transaction() as s:
            s["jobs"][jid]["events"].append({"time": time.time(), "message": message})

    def report_wait(self, worker):
        self._pulse(worker, lock_wait=True)

    def _pulse(self, worker, **values):
        with self._pulse_lock:
            path = self.sections.worker_path(worker)
            record = read_json(path, {})
            record.pop("lock_wait", None)
            record.update(values, updated=time.time())
            atomic_json(path, record)

    def worker_status(self, worker, **values):
        doc = self._document()
        if doc["schema"] == 2:
            if worker not in doc["meta"]["workers"]:
                with self.transaction() as s:
                    s["workers"].setdefault(worker, {})
            self._pulse(worker, **values)
            return
        with self.transaction() as s:
            s["workers"].setdefault(worker, {}).update(values, updated=time.time())
