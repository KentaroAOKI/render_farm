"""Denoise masterLayer OCIO PNGs or native Beauty PNGs and export ProRes 4444 MOVs."""
import argparse
import json
import shutil
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from farm.common import FileLock, atomic_json, inside, python_command, read_json, sha256
from farm.results import readable
from farm.worker import worker_config


def sequences(folder):
    manifest = read_json(folder / "manifest.json")
    if not manifest.get("verified"):
        raise ValueError("unverified render manifest")
    settings = manifest["job"]["settings"]
    expected = list(range(settings["start"], settings["end"] + 1, settings["step"]))
    # The worker records the exact source EXR and the hash of the display PNG.
    # Match by source as well as camera/frame so a different view cannot slip in.
    ocio = {}
    for png in manifest.get("ocio_png", []):
        key = (png["camera"], png["frame"], Path(png["source"]))
        if key in ocio:
            raise ValueError(f"Duplicate OCIO PNG: {key}")
        ocio[key] = png
    use_ocio = bool(ocio) or settings.get("format", "").lower() == "exr"
    groups = defaultdict(list)
    for frame in manifest["frames"].values():
        if use_ocio and frame["layer"] not in ("defaultRenderLayer", "masterLayer"):
            continue
        beauty = [f for f in frame["files"] if f.get("pass") == "beauty"]
        if len(beauty) != 1:
            raise ValueError(f"expected one Beauty image for {frame.get('unit', frame['frame'])}")
        image = beauty[0]
        source = Path(image["path"])
        if source.suffix.lower() == ".exr":
            target = source.parent.parent / "OCIO_PNG" / source.with_suffix(".png").name
            png = ocio.get((frame["camera"], frame["frame"], source))
            if (not png or Path(png["path"]) != target
                    or source.parent.parent.name.lower() != "masterlayer"):
                raise ValueError(f"Missing or mismatched masterLayer OCIO PNG for {source}")
            if (png["width"], png["height"]) != (image["width"], image["height"]):
                raise ValueError(f"OCIO PNG size mismatch: {target}")
            image = png
        groups[frame["layer"], frame["camera"]].append((frame["frame"], image))
    if not groups:
        if use_ocio:
            raise ValueError("No masterLayer Beauty sequence for OCIO PNG export")
        raise ValueError("empty render manifest")
    if use_ocio:
        missing = set(settings.get("cameras", [])) - {camera for _, camera in groups}
        if missing:
            raise ValueError(f"Missing masterLayer cameras: {sorted(missing)}")
    for index, ((layer, camera), frames) in enumerate(sorted(groups.items()), 1):
        frames.sort(key=lambda item: item[0])
        if not expected or [n for n, _ in frames] != expected:
            raise ValueError(f"incomplete Beauty sequence: {layer} {camera}")
        if any(Path(f["path"]).suffix.lower() != ".png" for _, f in frames):
            raise ValueError(f"PNG Beauty required: {layer} {camera}")
        name = f"g{index:02d}_{readable(layer)}_{readable(camera.split('|')[-1])}_fastdvd.mov"
        yield folder / "processed_FastDVDnet" / name, settings["fps"], [f for _, f in frames]


def encode(folder, work, fps, frames, config):
    for key in ("fastdvdnet_python", "fastdvdnet_model"):
        if not Path(config.get(key) or "").is_file():
            raise ValueError(f"Missing {key}. Configure this worker or see --help.")
    paths = []
    for frame in frames:
        path = inside(folder, frame["path"])
        if sha256(path) != frame["sha256"]:
            raise ValueError(f"Beauty hash mismatch: {path}")
        paths.append(str(path))
    request = work / "request.json"
    atomic_json(request, {"input": paths, "output": str(work), "fps": fps, "config": config,
                          "options": {"video": False, "fastdvdnet": True},
                          "result": str(work / "result.json")})
    subprocess.run(python_command(config["fastdvdnet_python"], ROOT / "farm/post_entry.py", [request]),
                   check=True)
    report = read_json(work / "result.json")
    if not report["verified"] or report["frames"] != len(frames):
        raise ValueError("FastDVDnet sequence failed verification")


def restore_pngs(ffmpeg, video, work, fps, count):
    pattern = str(work / "frame.%06d.png")
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-xerror"]
    subprocess.run([*cmd, "-i", str(video), "-map", "0:v:0", "-fps_mode", "passthrough",
                    "-pix_fmt", "rgb24", "-start_number", "0", pattern], check=True)
    def decoded(inputs):
        output = subprocess.check_output([*cmd, *inputs, "-map", "0:v:0", "-pix_fmt", "rgb24",
                                          "-f", "framemd5", "-"], text=True)
        return [line for line in output.splitlines() if not line.startswith("#")]
    rate = str(Fraction(str(fps)))
    original = decoded(["-i", str(video)])
    restored = decoded(["-framerate", rate, "-start_number", "0", "-i", pattern])
    if len(original) != count or original != restored:
        raise ValueError("Recovered PNG frames do not match the AVI")


def verify_mov(video, config, frames, fps):
    probe = Path(config["ffmpeg"]).with_name("ffprobe.exe")
    metadata = json.loads(subprocess.check_output([
        str(probe), "-v", "error", "-select_streams", "v:0", "-show_streams",
        "-of", "json", str(video)], encoding="utf-8"))
    stream = metadata["streams"][0]
    if (stream["codec_name"] != "prores" or stream["codec_tag_string"] != "ap4h"
            or not stream["pix_fmt"].startswith("yuv444p")
            or int(stream.get("nb_frames", 0)) != len(frames)
            or Fraction(stream["avg_frame_rate"]) != Fraction(str(fps))
            or (stream["width"], stream["height"]) != (frames[0]["width"], frames[0]["height"])):
        raise ValueError(f"ProRes 4444 verification failed: {video}")


def write_mov(work, dest, pngs, frames, fps, config):
    video = work / "video.mov"
    # Pipe the ordered PNGs so negative, nonconsecutive and stepped frame numbers work.
    command = [config["ffmpeg"], "-nostdin", "-v", "error", "-xerror", "-n",
               "-f", "image2pipe", "-framerate", str(Fraction(str(fps))), "-c:v", "png",
               "-i", "pipe:0", "-an", "-vf", "scale=out_color_matrix=bt709",
               "-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuv444p10le",
               "-colorspace", "bt709", "-movflags", "+write_colr", str(video)]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as process:
        try:
            for frame in frames:
                with (pngs / Path(frame["path"]).name).open("rb") as source:
                    shutil.copyfileobj(source, process.stdin, length=1024 * 1024)
            process.stdin.close()
            if process.wait() != 0:
                raise ValueError(f"ProRes encoding failed: {dest}")
        finally:
            if process.poll() is None:
                process.kill()
    verify_mov(video, config, frames, fps)
    subprocess.run([config["ffmpeg"], "-nostdin", "-v", "error", "-xerror", "-i", str(video),
                    "-map", "0:v:0", "-f", "null", "-"], check=True)
    video.rename(dest)


def export(folder, dest, fps, frames, config):
    pngs = folder / "raw_FastDVDnet" / dest.stem
    names = [Path(frame["path"]).name for frame in frames]
    if len(set(name.casefold() for name in names)) != len(names):
        raise ValueError("Duplicate Beauty filenames")
    with FileLock(ROOT / "data" / f"fastdvd_{folder.name}.lock", timeout=0):
        dest.parent.mkdir(exist_ok=True)
        pngs.parent.mkdir(exist_ok=True)
        if pngs.exists() and not set(names).issubset(p.name for p in pngs.iterdir() if p.is_file()):
            raise ValueError(f"Incomplete existing PNG sequence: {pngs}")
        if dest.is_file():
            verify_mov(dest, config, frames, fps)
            if pngs.is_dir():
                print("SKIP", dest, flush=True)
                return
        with TemporaryDirectory(prefix=".fastdvd-", dir=folder) as tmp:
            work = Path(tmp)
            if not pngs.is_dir():
                avi = dest.with_suffix(".avi")
                if not avi.is_file():
                    avi = folder / avi.name
                if avi.is_file():
                    restore_pngs(config["ffmpeg"], avi, work, fps, len(frames))
                else:
                    encode(folder, work, fps, frames, config)
                staged = work / "pngs"
                staged.mkdir()
                for index, name in enumerate(names):
                    (work / f"frame.{index:06d}.png").rename(staged / name)
                staged.rename(pngs)
            if not dest.is_file():
                write_mov(work, dest, pngs, frames, fps, config)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scene", help="exact results folder name (default: all publications)")
    parser.add_argument("--dry-run", action="store_true", help="list outputs without processing")
    parser.add_argument("--python", dest="fastdvdnet_python", help="Python with torch, numpy and Pillow")
    parser.add_argument("--repo", dest="fastdvdnet_repo", help="FastDVDnet source directory")
    parser.add_argument("--model", dest="fastdvdnet_model", help="pretrained model.pth")
    args = parser.parse_args()
    config = {} if args.dry_run else worker_config(ROOT)
    for key in ("fastdvdnet_python", "fastdvdnet_repo", "fastdvdnet_model"):
        if getattr(args, key):
            config[key] = str(Path(getattr(args, key)).resolve())
    if args.fastdvdnet_repo and not args.fastdvdnet_model:
        config["fastdvdnet_model"] = str(Path(config["fastdvdnet_repo"]) / "model.pth")
    folders = sorted(p.parent for p in (ROOT / "results").glob("*/manifest.json")
                     if args.scene is None or p.parent.name == args.scene)
    if not folders:
        parser.exit(1, "No matching published render.\n")
    failed = 0
    for folder in folders:
        try:
            for dest, fps, frames in sequences(folder):
                print(f"{dest} ({len(frames)} frames, {fps} fps)", flush=True)
                if not args.dry_run:
                    export(folder, dest, fps, frames, config)
        except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
            print(f"ERROR {folder.name}: {exc}", file=sys.stderr)
            failed += 1
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
