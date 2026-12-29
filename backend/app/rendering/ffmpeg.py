"""Build and execute FFmpeg layouts from validated edit decisions."""
from pathlib import Path
from functools import lru_cache
import logging
import shutil
import subprocess
from uuid import uuid4

from app.editing.edl import EditPlan, LayoutCut
from app.ingestion.media_tools import MediaToolError, executables, probe_media


ROOT = Path(__file__).resolve().parents[3]
log = logging.getLogger(__name__)


@lru_cache(maxsize=4)
def _nvenc_available(ffmpeg: str) -> bool:
    """Test actual one-frame hardware encoding, not just FFmpeg's compiled encoder list."""
    try:
        # NVENC rejects tiny frames even when the device and encoder work.
        probe = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                                "-i", "color=c=black:s=256x256:r=1:d=1", "-frames:v", "1",
                                "-c:v", "h264_nvenc", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=15)
        return probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _face_crop(cut: LayoutCut, source_width: int, source_height: int) -> str:
    region = cut.facecam_region
    if region is None:
        raise ValueError("Facecam layout has no source region")
    width = max(2, int(region.width * source_width) // 2 * 2)
    height = max(2, int(region.height * source_height) // 2 * 2)
    x = min(source_width - width, int(region.x * source_width))
    y = min(source_height - height, int(region.y * source_height))
    return f"crop={width}:{height}:{x}:{y}"


def _gameplay_crop(cut: LayoutCut, width: int, height: int,
                   duration: float) -> str | None:
    """Return an eased source crop only if the portrait window retains protected HUD."""
    focus = cut.gameplay_focus
    if focus is None or duration <= 0:
        return None
    crop_width = min(width, max(2, round(height * 9 / 16 / 2) * 2))
    if crop_width >= width:
        return None
    max_x = width - crop_width
    positions = [max(0.0, min(float(max_x), center * width - crop_width / 2))
                 for center in (focus.start_x, focus.end_x)]
    margin = crop_width * focus.safe_margin
    for region in cut.protected_regions:
        left, right = region.x * width, (region.x + region.width) * width
        if any(left < x + margin or right > x + crop_width - margin for x in positions):
            return None
    start, end = positions
    x = f"{start:.2f}+({end - start:.2f})*(0.5-0.5*cos(PI*t/{duration:.3f}))"
    return f"crop={crop_width}:{height}:{x}:0,scale=1080:1920"


def _cut_filters(index: int, cut: LayoutCut, source_label: str,
                 source_width: int, source_height: int, fps: int,
                 trim_start: float, trim_end: float) -> list[str]:
    base = f"s{index}"
    cut_label = f"cut{index}"
    start, end = trim_start, trim_end
    output = [f"{source_label}trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS"]
    if cut.mode == "gameplay_full":
        crop = _gameplay_crop(cut, source_width, source_height, end - start)
        if crop is not None:
            output[-1] += f",{crop}[{base}layout]"
        else:
            output[-1] += f",split=2[{base}bg][{base}fg]"
            output.append(f"[{base}bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:1[{base}blur]")
            output.append(f"[{base}fg]scale=1080:1920:force_original_aspect_ratio=decrease[{base}fit]")
            output.append(f"[{base}blur][{base}fit]overlay=(W-w)/2:(H-h)/2[{base}layout]")
    elif cut.mode == "gameplay_with_facecam":
        output[-1] += f",split=3[{base}bg][{base}fg][{base}face]"
        output.append(f"[{base}bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:1[{base}blur]")
        output.append(f"[{base}fg]scale=1080:1920:force_original_aspect_ratio=decrease[{base}fit]")
        output.append(f"[{base}blur][{base}fit]overlay=(W-w)/2:(H-h)/2[{base}game]")
        output.append(f"[{base}face]{_face_crop(cut, source_width, source_height)},scale=500:400:force_original_aspect_ratio=decrease,"
                      f"pad=500:400:(ow-iw)/2:(oh-ih)/2:black[{base}pip]")
        output.append(f"[{base}game][{base}pip]overlay=290:130[{base}layout]")
    elif cut.mode == "facecam_reaction":
        crop = _face_crop(cut, source_width, source_height)
        output[-1] += f",split=2[{base}bg][{base}face]"
        output.append(f"[{base}bg]{crop},scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:1[{base}blur]")
        output.append(f"[{base}face]{crop},scale=1080:1920:force_original_aspect_ratio=decrease[{base}fit]")
        output.append(f"[{base}blur][{base}fit]overlay=(W-w)/2:(H-h)/2[{base}layout]")
    elif cut.mode == "facecam_top":
        face_height = 640
        game_height = 1920 - face_height
        output[-1] += f",split=2[{base}game][{base}face]"
        output.append(f"[{base}game]split=2[{base}gamebg][{base}gamefg]")
        output.append(f"[{base}gamebg]scale=1080:{game_height}:force_original_aspect_ratio=increase,crop=1080:{game_height},boxblur=20:1[{base}gameblur]")
        output.append(f"[{base}gamefg]scale=1080:{game_height}:force_original_aspect_ratio=decrease[{base}gamefit]")
        output.append(f"[{base}gameblur][{base}gamefit]overlay=(W-w)/2:(H-h)/2[{base}bottom]")
        output.append(f"[{base}face]{_face_crop(cut, source_width, source_height)},scale=1080:{face_height}:force_original_aspect_ratio=decrease," 
                      f"pad=1080:{face_height}:(ow-iw)/2:(oh-ih)/2:black[{base}top]")
        output.append(f"[{base}top][{base}bottom]vstack=inputs=2[{base}layout]")
    elif cut.mode in {"vertical_split", "reaction_strip"}:
        game_height = 960 if cut.mode == "vertical_split" else 1400
        face_height = 1920 - game_height
        output[-1] += f",split=2[{base}game][{base}face]"
        output.append(f"[{base}game]scale=1080:{game_height}:force_original_aspect_ratio=decrease,"
                      f"pad=1080:{game_height}:(ow-iw)/2:(oh-ih)/2:black[{base}top]")
        output.append(f"[{base}face]{_face_crop(cut, source_width, source_height)},"
                      f"scale=1080:{face_height}:force_original_aspect_ratio=decrease,"
                      f"pad=1080:{face_height}:(ow-iw)/2:(oh-ih)/2:black[{base}bottom]")
        output.append(f"[{base}top][{base}bottom]vstack=inputs=2[{base}layout]")
    else:
        raise ValueError(f"Unknown layout: {cut.mode}")
    output.append(f"[{base}layout]fps={fps},settb=AVTB,setsar=1,format=yuv420p[{cut_label}]")
    return output


def render_video(source: Path, destination: Path, plan: EditPlan,
                 has_audio: bool, has_captions: bool, preset: str = "veryfast",
                 encoder_mode: str = "auto") -> str:
    ffmpeg, _ = executables()
    metadata = probe_media(source)
    video = next((item for item in metadata.get("streams", []) if item.get("codec_type") == "video"), None)
    if video is None:
        raise MediaToolError("Mezzanine has no video")
    source_width, source_height = int(video["width"]), int(video["height"])
    cuts = plan.video_segments
    filters: list[str] = []
    fades = {index: transition.duration for index, cut in enumerate(cuts[:-1])
             for transition in plan.transitions if abs(cut.end - transition.at) < 0.002}
    cut_durations: list[float] = []
    if len(cuts) > 1:
        labels = "".join(f"[source{index}]" for index in range(len(cuts)))
        filters.append(f"[0:v:0]split={len(cuts)}{labels}")
    for index, cut in enumerate(cuts):
        trim_start = cut.start - fades.get(index - 1, 0) / 2
        trim_end = cut.end + fades.get(index, 0) / 2
        cut_durations.append(trim_end - trim_start)
        filters.extend(_cut_filters(index, cut, f"[source{index}]" if len(cuts) > 1 else "[0:v:0]",
                                    source_width, source_height, plan.canvas.fps,
                                    trim_start, trim_end))
    if len(cuts) > 1:
        if not fades:
            labels = "".join(f"[cut{index}]" for index in range(len(cuts)))
            filters.append(f"{labels}concat=n={len(cuts)}:v=1:a=0[assembled]")
            final_label = "[assembled]"
        else:
            final_label = "[cut0]"
            assembled_duration = cut_durations[0]
            for index in range(1, len(cuts)):
                label = f"[joined{index}]"
                fade = fades.get(index - 1)
                if fade is None:
                    filters.append(f"{final_label}[cut{index}]concat=n=2:v=1:a=0{label}")
                    assembled_duration += cut_durations[index]
                else:
                    offset = assembled_duration - fade
                    filters.append(f"{final_label}[cut{index}]xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}{label}")
                    assembled_duration += cut_durations[index] - fade
                final_label = label
    else:
        final_label = "[cut0]"
    caption_alias = None
    if has_captions:
        stage = ROOT / "storage" / ".render_filter_stage"
        stage.mkdir(parents=True, exist_ok=True)
        caption_alias = stage / f"{uuid4().hex}.ass"
        shutil.copyfile(destination.parent / "captions.ass", caption_alias)
        ass_path = caption_alias.relative_to(ROOT).as_posix()
        filters.append(f"{final_label}ass=filename={ass_path},format=yuv420p[vout]")
    else:
        filters.append(f"{final_label}format=yuv420p[vout]")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
               "-filter_complex", ";".join(filters), "-map", "[vout]"]
    if has_audio:
        audio_filters = []
        if plan.audio.gain_db:
            audio_filters.append(f"volume={plan.audio.gain_db:.2f}dB")
        if plan.audio.normalise:
            audio_filters.extend(["loudnorm=I=-16:TP=-1.5:LRA=11", "aresample=48000"])
        audio_filters.append("alimiter=limit=0.8:level=0")
        command.extend(["-map", "0:a:0", "-af", ",".join(audio_filters), "-c:a", "aac", "-b:a", "192k"])
    try:
        if encoder_mode not in {"auto", "cpu", "nvenc"}:
            raise ValueError("Unknown render encoder mode")
        if encoder_mode == "nvenc" and not _nvenc_available(ffmpeg):
            raise MediaToolError("NVENC selected but no usable NVIDIA encoder is available")
        candidates = ["h264_nvenc", "libx264"] if encoder_mode == "auto" and _nvenc_available(ffmpeg) else [
            "h264_nvenc" if encoder_mode == "nvenc" else "libx264"]
        common = ["-pix_fmt", "yuv420p", "-movflags", "+faststart",
                  "-metadata:s:v:0", "rotate=0", str(destination)]
        for encoder in candidates:
            settings = (["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "0"]
                        if encoder == "h264_nvenc" else
                        ["-c:v", "libx264", "-preset", preset, "-crf", "21"])
            result = subprocess.run([*command, *settings, *common], cwd=ROOT,
                                    capture_output=True, text=True, timeout=900)
            if result.returncode == 0:
                return encoder
            if encoder == "h264_nvenc" and encoder_mode == "auto":
                log.warning("NVENC render failed, retrying with CPU encoder: %s", result.stderr[-500:])
                continue
            raise MediaToolError(f"Video render failed: {result.stderr[-1200:]}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaToolError(f"Video render failed: {exc}") from exc
    finally:
        if caption_alias is not None:
            caption_alias.unlink(missing_ok=True)
    raise MediaToolError("Video render failed with all available encoders")
