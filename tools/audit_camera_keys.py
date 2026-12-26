"""Read-only survey of keyed render-camera motion for registered scenes."""
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.store import Store
state = Store(root).read()
survey = json.loads((root / "data" / "scene_range_audit.json").read_text(encoding="utf-8"))
from_job = {j["scene_id"]: j for j in state["jobs"].values() if j["state"] != "deleted"}

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

out = {"results": []}
for index, item in enumerate(survey["results"], 1):
    scene = state["scenes"][item["scene_id"]]
    job = from_job.get(item["scene_id"])
    cameras = job["settings"]["cameras"] if job else [c["name"] for c in scene["metadata"]["cameras"]
               if c.get("renderable")]
    row = {"scene_id": item["scene_id"], "scene": item["scene"], "start": item["start"],
           "end": item["end"], "cameras": cameras, "camera_keys": []}
    try:
        cmds.file(item["path"], open=True, force=True, prompt=False,
                  executeScriptNodes=False, loadReferenceDepth="none")
        for camera in cameras:
            transform = (cmds.listRelatives(camera, parent=True, fullPath=True) or [camera])[0]
            for node in (transform, camera):
                if not cmds.objExists(node):
                    continue
                keys = cmds.keyframe(node, query=True, timeChange=True) or []
                row["camera_keys"].append({"node": node,
                    "first": min(keys) if keys else None,
                    "last": max(keys) if keys else None,
                    "before": sum(value < item["start"] for value in keys),
                    "after": sum(value > item["end"] for value in keys)})
    except Exception as exc:
        row["error"] = str(exc)
    out["results"].append(row)
    tmp = root / "data" / "camera_key_audit.json.tmp"
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, root / "data" / "camera_key_audit.json")
    print(f"CAMERA {index}/{len(survey['results'])} {item['scene']}", flush=True)
os._exit(0)
