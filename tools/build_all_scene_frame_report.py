"""Join the read-only Maya surveys into a reviewable scene inventory."""
import csv
import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from farm.common import read_json
from farm.store import Store


def build_report(root):
    audit = json.loads((root / "data/scene_range_audit.json").read_text(encoding="utf-8"))
    cameras = json.loads((root / "data/camera_key_audit.json").read_text(encoding="utf-8"))
    store = Store(root)
    state = store.read()
    camera_by_scene = {row["scene_id"]: row for row in cameras["results"]}
    jobs = {job["scene_id"]: job for job in state["jobs"].values() if job["state"] != "deleted"}
    notes = read_json(root / "data/scene_review_notes.json", {})
    movies = {}
    ffprobe = root / "bin/ffprobe.exe"


    def preview(scene_id, name):
        project_id = state["scenes"].get(scene_id, {}).get("project_id")
        project = state["projects"].get(project_id)
        if not project:
            return "", ""
        if project_id not in movies:
            folder = store.project_path(project) / "movies"
            movies[project_id] = {p.stem: p for p in sorted(folder.glob("*.avi"))}
        candidates = movies[project_id]
        movie = candidates.get(name)
        if movie is None:
            movie = next((p for stem, p in reversed(candidates.items())
                          if stem.rpartition("_")[0] == name and stem not in scene_names[project_id]), None)
        if movie is None:
            return "", ""
        result = subprocess.run([str(ffprobe), "-v", "error", "-select_streams", "v:0",
                                 "-show_entries", "stream=nb_frames", "-of", "default=nw=1:nk=1",
                                 str(movie)], capture_output=True, text=True, check=True)
        return movie.name, result.stdout.strip()


    scene_names = {}
    for scene in state["scenes"].values():
        scene_names.setdefault(scene.get("project_id"), set()).add(Path(scene["name"]).name)

    fields = ["scene", "job_state", "range_source", "configured_start", "configured_end",
              "playback_start", "playback_end", "animation_start", "animation_end",
              "scene_first_key", "scene_last_key", "keys_before_start", "keys_after_end",
              "direct_camera_first_key", "direct_camera_last_key", "camera_keys_before_start",
              "camera_keys_after_end", "expressions_without_refs", "references_unloaded",
              "visual_tail_estimate", "existing_preview", "preview_frame_count",
              "recommended_start", "recommended_end", "assessment"]
    path = root / "data/all_scene_frame_audit.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fields)
        writer.writeheader()
        for item in audit["results"]:
            name = item["scene"].split("/")[-1]
            camera = camera_by_scene[item["scene_id"]]
            direct = camera["camera_keys"]
            firsts = [entry["first"] for entry in direct if entry["first"] is not None]
            lasts = [entry["last"] for entry in direct if entry["last"] is not None]
            playback = item["playback"] or {}
            animation = item["animation_range"] or {}
            job = jobs.get(item["scene_id"])
            note = notes.get(item["scene_id"], {})
            movie, frame_count = preview(item["scene_id"], name)
            if note.get("assessment"):
                assessment = note["assessment"]
            elif sum(entry["after"] for entry in direct):
                assessment = "設定終了後にレンダーカメラの直接キー。映像変化は未確認"
            elif sum(entry["before"] for entry in direct):
                assessment = "設定開始前にレンダーカメラの直接キー。映像変化は未確認"
            elif item["keys_before_start"] or item["keys_after_end"]:
                assessment = "設定範囲外にシーン本体のキー。画面への影響は未確認"
            else:
                assessment = "シーン本体の範囲外キーなし。参照・式・映像は未確認"
            writer.writerow({
                "scene": name, "job_state": job["state"] if job else "未投入",
                "range_source": "job" if job else "playback", "configured_start": item["start"],
                "configured_end": item["end"], "playback_start": playback.get("start"),
                "playback_end": playback.get("end"), "animation_start": animation.get("start"),
                "animation_end": animation.get("end"), "scene_first_key": item["first_key"],
                "scene_last_key": item["last_key"], "keys_before_start": item["keys_before_start"],
                "keys_after_end": item["keys_after_end"],
                "direct_camera_first_key": min(firsts) if firsts else "",
                "direct_camera_last_key": max(lasts) if lasts else "",
                "camera_keys_before_start": sum(entry["before"] for entry in direct),
                "camera_keys_after_end": sum(entry["after"] for entry in direct),
                "expressions_without_refs": item["expressions"],
                "references_unloaded": item["reference_nodes"],
                "visual_tail_estimate": note.get("visual_tail_estimate", ""),
                "existing_preview": movie,
                "preview_frame_count": frame_count,
                "recommended_start": "", "recommended_end": "", "assessment": assessment,
            })
    return path


if __name__ == "__main__":
    print(build_report(root))
