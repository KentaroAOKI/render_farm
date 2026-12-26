"""Immutable state sections. Only the manifest replacement commits a transaction."""
import copy
import re
import uuid
from contextlib import suppress

from .common import atomic_json, read_json

SECTIONS = ("projects", "settings", "scenes", "queue", "history")
ARCHIVE = {"complete", "deleted", "failed"}
PROGRESS = {"state", "completed", "total", "unit", "elapsed", "work", "error",
            "restarts", "maya_pid", "attempt", "loading_started", "loading_seconds",
            "max_frame_seconds", "updated"}


def partition(state):
    parts = {k: state[k] for k in ("projects", "settings", "scenes")}
    parts.update(queue={}, history={})
    for jid, job in state["jobs"].items():
        parts["history" if job.get("state") in ARCHIVE else "queue"][jid] = job
    meta = {k: v for k, v in state.items() if k not in parts and k != "jobs"}
    # Keep unregistered projects out of the hot path as well.
    if "project_history" in meta:
        parts["project_history"] = meta.pop("project_history")
    return meta, parts


class Sections:
    def __init__(self, path):
        self.path = path
        self.data = path.parent
        self.cache = {}

    def location(self, key, ref):
        if key not in (*SECTIONS, "project_history") or not re.fullmatch("[a-f0-9]{16}", ref):
            raise ValueError("管理データの参照が不正です")
        return self.data / "sections" / (key + "_" + ref + ".json")

    def load(self, doc, key):
        ref = doc["sections"][key]
        entry = self.cache.get(key)
        if not entry or entry[0] != ref:
            value = read_json(self.location(key, ref))
            if value is None:
                raise FileNotFoundError(f"管理データが見つかりません: {key} {ref}")
            entry = (ref, value)
            self.cache[key] = entry
        return entry[1]

    def unpack(self, doc):
        if doc.get("schema") != 2 or not set(SECTIONS) <= doc["sections"].keys():
            raise ValueError("未対応または破損した管理データです")
        parts = {k: self.load(doc, k) for k in doc["sections"]}
        queue, history = parts.pop("queue"), parts.pop("history")
        if queue.keys() & history.keys():
            raise ValueError("キューと履歴にジョブが重複しています")
        jobs = {**queue, **history}
        if set(doc["order"]) != jobs.keys() or len(doc["order"]) != len(jobs):
            raise ValueError("ジョブ一覧と保存データが一致しません")
        return copy.deepcopy({**doc["meta"], **parts, "jobs": {k: jobs[k] for k in doc["order"]}})

    def commit(self, state, previous=None):
        meta, parts = partition(state)
        old_refs = previous["sections"] if previous else {}
        refs = {}
        for key, value in parts.items():
            if key in old_refs and self.load(previous, key) == value:
                refs[key] = old_refs[key]
                continue
            ref = uuid.uuid4().hex[:16]
            atomic_json(self.location(key, ref), value)
            refs[key] = ref
        doc = dict(schema=2, sections=refs, meta=meta, order=list(state["jobs"]))
        if previous == doc:
            return
        if not previous and self.unpack(doc) != state:
            raise ValueError("分割保存の照合に失敗しました")
        atomic_json(self.path, doc)
        # Retire only replaced files after commit. Readers of the old manifest retry.
        for key, ref in old_refs.items():
            if refs.get(key) != ref:
                with suppress(OSError):
                    self.location(key, ref).unlink(missing_ok=True)

    def progress_path(self, job):
        jid, token = job["id"], job["token"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", jid) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise ValueError("不正なジョブ識別子です")
        return self.data / "progress" / f"{jid}_{token}.json"

    def overlay(self, job):
        if job.get("token"):
            values = read_json(self.progress_path(job), {})
            job.update({k: v for k, v in values.items() if k in PROGRESS})
        return job

    def worker_path(self, worker):
        if not re.fullmatch(r"[\w.-]+", worker) or worker in (".", ".."):
            raise ValueError("不正なワーカー名です")
        return self.data.parent / "workers" / worker / "heartbeat.json"

    def live(self, state):
        for job in state["jobs"].values():
            self.overlay(job)
        for worker, record in state["workers"].items():
            pulse = read_json(self.worker_path(worker), {})
            if pulse and (pulse.get("updated") or 0) >= (record.get("updated") or 0):
                record.update(pulse)
        return state
