"""Select read-only survey rows without relying on project naming conventions."""
import argparse
import json


def select_scenes(root, *, sample_frames=False, argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--scene", action="append", required=True,
                        help="Scene ID, full survey name or unique short name. Repeat for more scenes.")
    if sample_frames:
        parser.add_argument("--frame", type=int, action="append",
                            help="Sample this frame. Repeat for additional frames.")
    args = parser.parse_args(argv)
    audit = json.loads((root / "data/scene_range_audit.json").read_text(encoding="utf-8"))
    selected = {}
    for value in args.scene:
        matches = [row for row in audit["results"] if row["scene_id"] == value]
        if not matches:
            matches = [row for row in audit["results"]
                       if value in (row["scene"], row["scene"].rsplit("/", 1)[-1])]
        if len(matches) != 1:
            parser.error(f"{value}: expected one scene, found {len(matches)}. Specify its scene ID.")
        selected[matches[0]["scene_id"]] = matches[0]
    return list(selected.values()), getattr(args, "frame", None)
