"""Sample the queued camera of each selected scene at the requested frames."""
import json
import os
from pathlib import Path

root = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.store import Store
from survey_selection import select_scenes
items, requested_frames = select_scenes(root, sample_frames=True)
state = Store(root).read()

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

for item in items:
    name = item["scene"].split("/")[-1]
    job = next((j for j in state["jobs"].values() if j["scene_id"] == item["scene_id"] and j["state"] != "deleted"), None)
    if not job or not job["settings"].get("cameras"):
        raise ValueError(f"No render camera configured for {item['scene']}")
    camera = job["settings"]["cameras"][0]
    transform = camera.rsplit("|", 1)[0]
    cmds.file(item["path"], open=True, force=True, prompt=False,
              executeScriptNodes=False, loadReferenceDepth="none")
    results = []
    frames = requested_frames or (item["start"] - 1, item["start"], item["end"], item["end"] + 1)
    for frame in frames:
        cmds.currentTime(frame, edit=True)
        results.append({"frame": frame, "camera_world_matrix": cmds.xform(transform, query=True, matrix=True, worldSpace=True),
                        "focal_length": cmds.getAttr(camera + ".focalLength")})
    print(json.dumps({"scene": name, "camera": camera, "values": results}, ensure_ascii=False), flush=True)
os._exit(0)
