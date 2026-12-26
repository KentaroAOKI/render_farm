"""Read-only Maya keyframe survey for every registered render-farm scene.

This intentionally skips references for speed. Its key times are screening data,
not a claim that the selected camera image changes at those times.
"""
import json
import os
from pathlib import Path
import sys
import time

sys.dont_write_bytecode = True
root = Path(sys.argv[1]).resolve()
report_path = root / "data" / "scene_range_audit.json"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.store import Store
state = Store(root).read()
jobs = {}
for job in state["jobs"].values():
    if job["state"] != "deleted":
        jobs.setdefault(job["scene_id"], job)
existing = {}
if report_path.exists():
    try:
        previous = json.loads(report_path.read_text(encoding="utf-8"))
        existing = {item["scene_id"]: item for item in previous["results"]}
    except (OSError, ValueError, KeyError):
        pass

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

report = {"created": time.time(), "state_revision": state["revision"], "results": []}
scenes = sorted(state["scenes"].values(), key=lambda scene: scene["name"].casefold())
for index, scene in enumerate(scenes, 1):
    project = root / state["projects"][scene["project_id"]]["path"]
    path = project / scene["relative"]
    job = jobs.get(scene["id"])
    if job:
        start, end = int(job["settings"]["start"]), int(job["settings"]["end"])
    else:
        playback = scene["metadata"]["ranges"]["playback"]
        start, end = int(playback["start"]), int(playback["end"])
    item = {"scene_id": scene["id"], "scene": scene["name"], "path": str(path),
            "source_mtime_ns": path.stat().st_mtime_ns, "job_id": job["id"] if job else None,
            "job_state": job["state"] if job else None, "start": start, "end": end,
            "playback": scene["metadata"]["ranges"].get("playback"),
            "animation_range": scene["metadata"]["ranges"].get("animation")}
    old = existing.get(scene["id"])
    if (old and old.get("source_mtime_ns") == item["source_mtime_ns"]
            and old.get("start") == start and old.get("end") == end and "curve_count" in old):
        item.update({key: old[key] for key in ("curve_count", "first_key", "last_key",
                    "keys_before_start", "keys_after_end", "expressions", "reference_nodes")})
    else:
        try:
            cmds.file(str(path), open=True, force=True, prompt=False,
                      executeScriptNodes=False, loadReferenceDepth="none")
            curves = cmds.ls(type="animCurve") or []
            times = []
            before = after = 0
            for curve in curves:
                try:
                    keys = cmds.keyframe(curve, query=True, timeChange=True) or []
                except RuntimeError:
                    continue
                times.extend(keys)
                before += sum(value < start for value in keys)
                after += sum(value > end for value in keys)
            item.update(curve_count=len(curves), first_key=min(times) if times else None,
                        last_key=max(times) if times else None,
                        keys_before_start=before, keys_after_end=after,
                        expressions=len(cmds.ls(type="expression") or []),
                        reference_nodes=len([node for node in cmds.ls(type="reference") or []
                                             if node != "sharedReferenceNode"]))
        except Exception as exc:
            item["error"] = str(exc)
    report["results"].append(item)
    tmp = report_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, report_path)
    print(f"AUDIT {index}/{len(scenes)} {scene['name']}", flush=True)

sys.stdout.flush()
os._exit(0)
