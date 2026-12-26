"""Evaluate the two render cameras with direct keys past queued endpoints."""
import json
import os
from pathlib import Path

root = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.store import Store
state = Store(root).read()
audit = json.loads((root / "data/scene_range_audit.json").read_text(encoding="utf-8"))
items = {item["scene"].split("/")[-1]: item for item in audit["results"]}

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

for name in ("c130", "c138", "c148"):
    item = items[name]
    scene = state["scenes"][item["scene_id"]]
    job = next(j for j in state["jobs"].values() if j["scene_id"] == item["scene_id"] and j["state"] != "deleted")
    camera = job["settings"]["cameras"][0]
    transform = camera.rsplit("|", 1)[0]
    cmds.file(item["path"], open=True, force=True, prompt=False,
              executeScriptNodes=False, loadReferenceDepth="none")
    results = []
    frames = (0, 1, 5, 6) if name == "c130" else (item["start"], item["end"], int(item["end"]) + 1, 100 if name == "c138" else 130)
    for frame in frames:
        cmds.currentTime(frame, edit=True)
        results.append({"frame": frame, "camera_world_matrix": cmds.xform(transform, query=True, matrix=True, worldSpace=True),
                        "focal_length": cmds.getAttr(camera + ".focalLength")})
    print(json.dumps({"scene": name, "camera": camera, "values": results}, ensure_ascii=False), flush=True)
os._exit(0)
