from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from media_pool import clip_prop, mpi_duration_frames, mpi_frames
from resolve_core import parse_fps


def _parse_ratio_fps(rate_str: Any) -> Optional[float]:
    if not rate_str:
        return None
    s = str(rate_str).strip()
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den != 0 and num > 0:
                return round(num / den, 4)
        except ValueError:
            return None
    try:
        v = float(s)
        return round(v, 4) if v > 0 else None
    except ValueError:
        return None


def ffprobe_info(path: str) -> Optional[Dict[str, Any]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not os.path.isfile(path):
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration",
                "-of",
                "json",
                path,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        st = streams[0]
        fmt = data.get("format") or {}
        # Prefer avg_frame_rate over r_frame_rate (r_frame_rate can be 90000/1 on VFR media)
        fps = _parse_ratio_fps(st.get("avg_frame_rate")) or _parse_ratio_fps(st.get("r_frame_rate"))
        raw_dur = st.get("duration")
        if raw_dur in (None, "", "N/A"):
            raw_dur = fmt.get("duration")
        duration = None
        if raw_dur not in (None, "", "N/A"):
            try:
                duration = float(raw_dur)
            except ValueError:
                duration = None
        return {
            "width": st.get("width"),
            "height": st.get("height"),
            "fps": fps,
            "nbFrames": int(st["nb_frames"]) if str(st.get("nb_frames", "")).isdigit() else None,
            "duration": duration,
        }
    except Exception:
        return None


def mpi_probe_info(mpi: Any) -> Optional[Dict[str, Any]]:
    raw_fps = clip_prop(mpi, "FPS")
    raw_res = clip_prop(mpi, "Resolution")
    fps = parse_fps(raw_fps, 0.0) if raw_fps not in (None, "") else None
    if fps == 0.0:
        fps = None
    nb_frames = mpi_frames(mpi)
    if nb_frames is None and fps:
        nb_frames = mpi_duration_frames(mpi, fps)
    width = height = None
    if isinstance(raw_res, str) and "x" in raw_res:
        parts = raw_res.lower().split("x", 1)
        if parts[0].strip().isdigit() and parts[1].strip().isdigit():
            width, height = int(parts[0].strip()), int(parts[1].strip())
    duration = round(nb_frames / fps, 4) if (nb_frames and fps and fps > 0) else None
    if fps is None and nb_frames is None and duration is None:
        return None
    return {
        "source": "resolve_metadata",
        "width": width,
        "height": height,
        "fps": round(fps, 4) if fps else None,
        "nbFrames": nb_frames,
        "duration": duration,
    }


def probe_mismatches(old: Dict[str, Any], new: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    if old.get("fps") and new.get("fps") and abs(old["fps"] - new["fps"]) > 0.05:
        out.append(f"fps_mismatch:{old['fps']}->{new['fps']}")
    if old.get("nbFrames") and new.get("nbFrames") and old["nbFrames"] != new["nbFrames"]:
        out.append(f"frame_count_mismatch:{old['nbFrames']}->{new['nbFrames']}")
    elif old.get("duration") is not None and new.get("duration") is not None and abs(float(old["duration"]) - float(new["duration"])) > 0.1:
        out.append(f"duration_mismatch:{round(float(old['duration']), 3)}s->{round(float(new['duration']), 3)}s")
    return out
