"""List scene-local animation curves keyed after the queued endpoint."""
import json
import os
from pathlib import Path

root = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farm.store import Store
state = Store(root).read()
audit = json.loads((root / "data/scene_range_audit.json").read_text(encoding="utf-8"))
items = {row["scene"].split("/")[-1]: row for row in audit["results"]}

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

for name in ("c138", "c146", "c148", "c165_a"):
    item = items[name]
    cmds.file(item["path"], open=True, force=True, prompt=False,
              executeScriptNodes=False, loadReferenceDepth="none")
    curves = []
    for curve in cmds.ls(type="animCurve") or []:
        times = cmds.keyframe(curve, query=True, timeChange=True) or []
        later = [time for time in times if time > item["end"]]
        if later:
            destinations = cmds.listConnections(curve + ".output", source=False, destination=True, plugs=True) or []
            curves.append({"curve": curve, "destinations": destinations[:3],
                           "last": max(later), "after_count": len(later)})
    print(json.dumps({"scene": name, "end": item["end"], "curves": curves}, ensure_ascii=False), flush=True)
os._exit(0)
