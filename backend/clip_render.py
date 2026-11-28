"""
ClipFlow - Clip renderer with facecam picture-in-picture.

One ffmpeg re-encode per clip: centre-crop/scale to the target aspect,
overlay the detected facecam as PiP (cropped from the same range file as
a second input), burn ASS captions, loudnorm audio.
"""

import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

from backend.config import CLIPS_DIR, settings

PIP_WIDTH = 340
PIP_MARGIN = 24
PIP_BORDER = 4
RANGE_PAD_S = 2.0

PIP_POSITIONS = ("top_right", "top_left", "bottom_right", "bottom_left", "side_right")


def _escape_filter_path(path: Path) -> str:
    posix_str = path.as_posix()
    if len(posix_str) > 1 and posix_str[1] == ":":
        return f"{posix_str[0]}\\:{posix_str[2:]}"
    return posix_str.replace("'", "'\\''")


def pip_overlay_xy(position: str) -> str:
    """Overlay x:y expressions for the PiP (w/h refer to the PiP stream)."""
    m = PIP_MARGIN
    if position == "top_left":
        return f"{m}:{m}"
    if position == "bottom_left":
        return f"{m}:H-h-{m}"
    if position == "bottom_right":
        return f"W-w-{m}:H-h-{m}"
    if position == "side_right":
        return f"W-w-{m}:(H-h)/2"
    # default top_right
    return f"W-w-{m}:{m}"


def render_clip_with_pip(
    range_file: Path,
    clip_id: str,
    start_time: float,
    end_time: float,
    facecam: Optional[Dict[str, Any]],
    subtitle_path: Optional[Path],
    output_format: str = "9:16",
    enable_captions: bool = True,
    pip_position: str = "bottom_right",
) -> Path:
    """Render one finished clip from a fetched range file.

    range_file starts RANGE_PAD_S before start_time (keyframe safety pad);
    the render seeks past the pad and trims exactly to [start, end].
    """
    duration = end_time - start_time
    if output_format == "1:1":
        out_w, out_h = 1080, 1080
    elif output_format == "16:9":
        out_w, out_h = 1920, 1080
    else:
        out_w, out_h = settings.output_width_9_16, settings.output_height_9_16

    output_mp4 = CLIPS_DIR / f"{clip_id}.mp4"
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    pos = pip_position if pip_position in PIP_POSITIONS else "bottom_right"

    # Main stream: seek past the pad, scale/crop to target, burn captions last.
    base_vf = (
        f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
        f"crop={out_w}:{out_h}"
    )
    filter_complex = f"[0:v]{base_vf}[base];"
    last_label = "base"

    cmd = [
        settings.ffmpeg_binary, "-y", "-v", "error",
        "-ss", f"{RANGE_PAD_S:.2f}", "-i", str(range_file),
    ]
    if facecam:
        cmd += ["-ss", f"{RANGE_PAD_S:.2f}", "-i", str(range_file)]
        x, y, w, h = facecam["x"], facecam["y"], facecam["w"], facecam["h"]
        # Crop the face box, scale to PiP width, thin white border.
        filter_complex += (
            f"[1:v]crop={w}:{h}:{x}:{y},"
            f"scale={PIP_WIDTH}:-2,"
            f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t={PIP_BORDER}[pip];"
        )
        xy = pip_overlay_xy(pos)
        filter_complex += f"[base][pip]overlay={xy}[pipout];"
        last_label = "pipout"

    if enable_captions and subtitle_path and subtitle_path.exists():
        escaped = _escape_filter_path(subtitle_path)
        filter_complex += f"[{last_label}]ass='{escaped}'[vout];"
        last_label = "vout"
    else:
        filter_complex += f"[{last_label}]null[vout];"
        last_label = "vout"

    cmd += [
        "-t", f"{duration:.2f}",
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "0:a",
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(output_mp4),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError(f"Clip render failed for {clip_id}: {r.stderr[-1500:]}")
    if not output_mp4.exists() or output_mp4.stat().st_size < 10000:
        raise RuntimeError(f"Clip render produced no usable file for {clip_id}.")
    return output_mp4
