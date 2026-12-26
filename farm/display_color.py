"""Maya view transform for published and dashboard EXRs."""
from pathlib import Path
import subprocess
import sys

from .common import command_flags, installations, inside, sha256, digest
from .process import terminate_owned


DEFAULT_VIEW = dict(configFilePath="<MAYA_RESOURCES>/OCIO-configs/Maya2022-default/config.ocio",
                    renderingSpaceName="ACEScg", displayName="sRGB", viewName="ACES 1.0 SDR-video")


def display_processor(settings, config):
    import PyOpenColorIO as ocio
    prefs = dict(settings or DEFAULT_VIEW)
    if not prefs.get("cmEnabled", True):
        return None, prefs
    path = prefs["configFilePath"]
    if "<MAYA_RESOURCES>" in path:
        versions = installations(config.get("maya_paths"))
        base = versions.get(prefs.get("maya_version")) or str(Path(sys.executable).parents[1])
        path = path.replace("<MAYA_RESOURCES>", (Path(base) / "resources").as_posix())
    prefs["resolved_config"] = path
    try:
        cfg = ocio.Config.CreateFromFile(path)
        transform = ocio.DisplayViewTransform(src=prefs["renderingSpaceName"],
                                              display=prefs["displayName"], view=prefs["viewName"])
        return cfg.getProcessor(transform).getDefaultCPUProcessor(), prefs
    except Exception as exc:
        raise RuntimeError(f"MayaのOCIO表示設定を読み込めません: {prefs}") from exc


def convert_sequence(ffmpeg, listing, targets, processor, log, guard):
    import numpy as np
    from PySide6.QtGui import QImage
    # PFM carries dimensions and unclipped linear floats through the pipe.
    args = [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-f", "concat", "-safe", "0",
            "-i", str(listing), "-fps_mode", "passthrough", "-pix_fmt", "gbrpf32le",
            "-c:v", "pfm", "-f", "image2pipe", "-"]
    with log.open("ab") as errors, subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors,
                                                    **command_flags()) as proc:
        try:
            for target in targets:
                guard()
                if proc.stdout.readline() != b"PF\n":
                    raise RuntimeError(f"EXRの読み込みに失敗しました: {target.name} / {log}")
                width, height = map(int, proc.stdout.readline().split())
                scale = float(proc.stdout.readline())
                data = proc.stdout.read(width * height * 12)
                pixels = np.frombuffer(data, dtype="<f4" if scale < 0 else ">f4")
                rgb = pixels.reshape(height, width, 3)[::-1].astype(np.float32, order="C", copy=True)
                if processor is not None:
                    processor.applyRGB(rgb)
                np.clip(rgb, 0, 1, out=rgb)
                pixels8 = (rgb * 255 + 0.5).astype(np.uint8)
                image = QImage(pixels8.data, width, height, width * 3, QImage.Format_RGB888)
                if not image.save(str(target), "PNG"):
                    raise OSError(f"表示用PNGを保存できません: {target}")
            if proc.stdout.read(1) or proc.wait():
                raise RuntimeError(f"EXRのデコード枚数または終了状態が異常です: {log}")
        finally:
            terminate_owned(proc)


def publish_master_pngs(directory, frames, work, config, guard):
    """Convert only the native Maya scene layer. Keep raw EXRs in frames."""
    groups = {}
    for frame in frames.values():
        if frame["layer"] != "defaultRenderLayer":
            continue
        for file in frame["files"]:
            path = Path(file["path"])
            if file.get("pass", "beauty") == "beauty" and path.suffix.lower() == ".exr":
                key = (frame["camera"], digest(frame.get("maya_view")))
                groups.setdefault(key, []).append((frame, file))
    if not groups:
        return []
    ffmpeg = config.get("ffmpeg")
    if not ffmpeg or not Path(ffmpeg).is_file():
        raise RuntimeError("masterLayerのOCIO変換に必要なFFmpegがありません。ワーカー設定を確認してください")
    from PySide6.QtGui import QImage
    log = work / "logs" / "master_ocio.log"
    log.parent.mkdir(exist_ok=True)
    listing = work / "master_ocio_inputs.txt"
    outputs = []
    for (camera, _), group in groups.items():
        guard()
        group.sort(key=lambda pair: pair[0]["frame"])
        processor, profile = display_processor(group[0][0].get("maya_view"), config)
        sources = [inside(directory, file["path"]) for _, file in group]
        targets = [p.parents[1] / "OCIO_PNG" / p.with_suffix(".png").name for p in sources]
        targets[0].parent.mkdir(exist_ok=True)
        listing.write_text("".join("file '" + p.as_posix().replace("'", "'\\''") + "'\n"
                                   for p in sources), encoding="utf-8")
        try:
            convert_sequence(ffmpeg, listing, targets, processor, log, guard)
        finally:
            listing.unlink(missing_ok=True)
        for (frame, file), target in zip(group, targets):
            image = QImage(str(target))
            if image.isNull() or (image.width(), image.height()) != (file["width"], file["height"]):
                raise ValueError("OCIO変換後のPNGを確認できません: " + str(target))
            outputs.append({"path": target.relative_to(directory).as_posix(), "camera": camera,
                            "frame": frame["frame"], "source": file["path"], "view": profile,
                            "width": image.width(), "height": image.height(),
                            "bytes": target.stat().st_size, "sha256": sha256(target)})
    return outputs
