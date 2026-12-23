"""Long-video assembly for the Clip Bin media pool.

A project is generated shot by shot and every run appends one card to the bin; the
archived MP4s then have to be stitched together by hand. This module does that
stitching in one pass: it resolves the shot order, reads the video already stored
inside each card, checks that the pieces are actually joinable, and concatenates
them with ffmpeg.

Two rules keep the result honest:

* The timeline is the shot number the Saver wrote into each card. Lineage
  (``parent_clip_id``) says which card a generation continued from, which is not
  the same as the order the finished film plays in, so it is not used here.
* ``meta.frames`` is a latent-domain number (see
  ``_shared.latent_steps_to_pixel_frames``) and is only used here to detect an
  untrimmed seam. Every number that reaches the output file is measured from the
  file itself with ffprobe.
* Nothing is silently dropped or silently retimed. A missing video, a broken
  lineage, or mismatched stream parameters is reported, and unless the caller
  opted out it raises instead of producing a plausible-looking bad film.
"""

import json
import logging
import math
import os
import re
import shutil
import subprocess
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .clip_bin_manager import (
    get_project_dir,
    load_project_index,
    sanitize_project_name,
    _find_ffprobe,
)

logger = logging.getLogger("minimax_clip_bin_long")

# Long films live beside the media pool, never inside a project folder, so the
# index rebuild and the gallery can never mistake them for a card.
LONG_DIR_NAME = "h3_long"

SHOT_NUMBER_RE = re.compile(r"(\d+)")

VARIANT_PREFER_UP = "优先二采（无则退回一采）"
VARIANT_ONLY_FIRST = "仅一采"
VARIANT_ONLY_UP = "仅二采"
VARIANT_POLICIES = (VARIANT_PREFER_UP, VARIANT_ONLY_FIRST, VARIANT_ONLY_UP)

JOIN_AUTO = "auto（参数一致无损直拷，否则重编码）"
JOIN_COPY = "copy（只允许无损直拷，参数不一致报错）"
JOIN_REENCODE = "reencode（统一重编码）"
JOIN_MODES = (JOIN_AUTO, JOIN_COPY, JOIN_REENCODE)

PLAYBACK_SPEED_OPTIONS = ("1.0x", "0.75x", "0.5x", "custom")


def parse_playback_speed(playback_speed, playback_speed_custom=1.0) -> float:
    """Returns the slow-motion factor stored by the cutting nodes, in (0, 1]."""
    choice = str(playback_speed if playback_speed is not None else "1.0x").strip()
    if choice.lower() == "custom":
        try:
            value = float(playback_speed_custom)
        except (TypeError, ValueError):
            raise ValueError("自定义切片慢放倍率必须是数字，收到 %r。" % (playback_speed_custom,))
        value = round(value, 1)
        if value <= 0 or value > 1.0:
            raise ValueError("自定义切片慢放倍率必须在 (0, 1.0] 之间（收到 %s）。" % value)
        return value
    text = choice[:-1] if choice.lower().endswith("x") else choice
    try:
        value = float(text)
    except ValueError:
        raise ValueError("未知的切片慢放倍率选项：%r。" % (playback_speed,))
    if value <= 0 or value > 1.0:
        raise ValueError("切片慢放倍率必须在 (0, 1.0] 之间（收到 %s）。" % value)
    return value


def output_frame_rate(base_fps, source_speed=1.0) -> float:
    """Returns the output rate that keeps every rendered frame after retiming."""
    base = float(base_fps)
    source = float(source_speed)
    if not math.isfinite(base) or base <= 0:
        raise ValueError("基准帧率必须是大于 0 的数字。")
    if not math.isfinite(source) or source <= 0:
        raise ValueError("切片慢放倍率必须是大于 0 的数字。")
    return base / source


def atempo_filter(speed: float) -> str:
    """Builds a pitch-preserving tempo chain compatible with older ffmpeg builds."""
    remaining = float(speed)
    if remaining <= 0:
        raise ValueError("音频变速倍率必须大于 0。")
    stages: List[float] = []
    while remaining > 2.0:
        stages.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        stages.append(0.5)
        remaining /= 0.5
    stages.append(remaining)
    return ",".join("atempo=%.6f" % stage for stage in stages)


def get_output_root() -> str:
    """Returns ComfyUI's output folder; long films are written under it."""
    try:
        import folder_paths
        return folder_paths.get_output_directory()
    except Exception:
        return "output"


def get_long_dir(project_name: str) -> str:
    """Returns and ensures the folder that holds this project's long films."""
    target = os.path.join(get_output_root(), LONG_DIR_NAME, sanitize_project_name(project_name))
    os.makedirs(target, exist_ok=True)
    return target


def list_bin_clips(project_name: str) -> List[Dict[str, Any]]:
    """Returns the project's card metadata, newest first, as stored in the index."""
    index = load_project_index(project_name)
    return [c for c in index.get("clips", []) if isinstance(c, dict) and c.get("clip_id")]


def find_clip(clips: List[Dict[str, Any]], reference: str) -> Optional[Dict[str, Any]]:
    """Resolves a clip_id exactly, or by substring of clip_id/shot_tag (newest match wins)."""
    ref = str(reference or "").strip()
    if not ref:
        return None
    for clip in clips:
        if clip.get("clip_id") == ref:
            return clip
    matched = [c for c in clips
               if ref in str(c.get("clip_id", "")) or ref in str(c.get("shot_tag", ""))]
    return matched[0] if matched else None


def parse_sequence(text: str) -> List[str]:
    """Splits a hand-written shot order into references."""
    return [part.strip() for part in re.split(r"[,\n;]+", str(text or "")) if part.strip()]


def shot_number(shot_tag: Any) -> Optional[int]:
    """Returns the first number in a shot tag, or None when the tag carries none.

    The Saver numbers a project Shot 1, Shot 2, ... in the order the film was
    generated, so that number is the timeline. It is read as an integer because
    "Shot 12" has to come after "Shot 2", not between Shot 1 and Shot 2.
    """
    match = SHOT_NUMBER_RE.search(str(shot_tag or ""))
    return int(match.group(1)) if match else None


def shot_sort_key(clip: Dict[str, Any]) -> Tuple[int, int, str, str]:
    """Sorts cards the way the film was made: shot number first, then creation time.

    A hand-written tag with no number keeps generation order and sorts after the
    numbered cards, so a mixed bin still reads top to bottom.
    """
    created_at = str(clip.get("created_at") or "")
    clip_id = str(clip.get("clip_id") or "")
    number = shot_number(clip.get("shot_tag"))
    if number is None:
        return (1, 0, created_at, clip_id)
    return (0, number, created_at, clip_id)


def resolve_shot_order(clips: List[Dict[str, Any]],
                       exclude_text: str = "",
                       clip_order: str = "") -> Tuple[List[str], List[str]]:
    """Works out which cards to join, and in what order.

    The bin is filled one shot at a time, so the default film is every card in the
    bin ordered by its shot number - it starts at Shot 4 when the earlier takes were
    deleted. ``exclude_text`` lists the cards switched off in the panel (a clip_id or
    part of a shot tag), which is how a rejected take or a branch is left out.
    Lineage is not used: it records which card a generation continued from, not the
    order the finished film plays in.

    ``clip_order`` is the order the user dragged the cards into on the panel, written
    as the same kind of references and read top to bottom. Cards it does not mention
    are appended in shot-number order, so a segment generated after the last drag
    still joins the film instead of silently disappearing; a reference it names that is
    no longer in the bin is silently skipped as stale project state.
    Stale exclusion references are simply ignored: a deleted card cannot be excluded
    again, and old widget state must not bury useful warnings under one line per card.

    Returns (clip_ids in join order, warnings).
    """
    warnings: List[str] = []
    if not clips:
        return [], ["项目库是空的，没有可拼接的镜头"]

    excluded = set()
    for ref in parse_sequence(exclude_text):
        clip = find_clip(clips, ref)
        if clip is not None:
            excluded.add(clip["clip_id"])

    manual: List[str] = []
    for ref in parse_sequence(clip_order):
        clip = find_clip(clips, ref)
        if clip is None:
            continue
        clip_id = str(clip["clip_id"])
        if clip_id in excluded or clip_id in manual:
            continue
        manual.append(clip_id)

    ordered = list(manual)
    ordered.extend(clip["clip_id"] for clip in sorted(clips, key=shot_sort_key)
                   if clip["clip_id"] not in excluded and clip["clip_id"] not in manual)
    if not ordered:
        return [], warnings + ["库里的镜头全被排除了，没有可拼接的片段"]
    return ordered, warnings


def numbering_gaps(clips: List[Dict[str, Any]]) -> List[str]:
    """Names the shot numbers missing from the bin between its first and last card.

    A hole means a take was deleted, so the film jumps without saying so. Excluding
    a card in the panel is not a hole - the caller passes the bin, not the join list.
    """
    numbers = [shot_number(clip.get("shot_tag")) for clip in clips]
    numbers = [number for number in numbers if number is not None]
    if len(numbers) < 2:
        return []
    present = set(numbers)
    missing = [number for number in range(min(numbers), max(numbers) + 1)
               if number not in present]
    if not missing:
        return []
    return ["库里没有 Shot %s 这段卡片，成片会直接从相邻镜头接过去" %
            "、Shot ".join(str(number) for number in missing)]

def pick_variant(meta: Dict[str, Any], policy: str) -> Tuple[str, str, Dict[str, Any]]:
    """Chooses which archived video to use for one card.

    Returns (variant label, video filename, that variant's meta). Single-variant
    cards have no variant dict; their label is "" and the policy does not apply.
    """
    variants = meta.get("variants") or {}
    if isinstance(variants, dict) and variants:
        if policy == VARIANT_ONLY_FIRST:
            order = ["一采"]
        elif policy == VARIANT_ONLY_UP:
            order = ["二采"]
        else:
            order = ["二采", "一采"]
        for name in order:
            variant = variants.get(name)
            if isinstance(variant, dict) and variant.get("has_video") and variant.get("video_file"):
                return name, str(variant["video_file"]), variant
        return "", "", {}

    if meta.get("has_video") and meta.get("video_file"):
        return "", str(meta["video_file"]), meta
    return "", "", {}


def _parse_rate(value: Any) -> float:
    """Converts an ffprobe rate such as 30000/1001 into frames per second."""
    text = str(value or "").strip()
    if not text or text in ("0/0", "N/A"):
        return 0.0
    num, _, den = text.partition("/")
    try:
        if den:
            divisor = float(den)
            return float(num) / divisor if divisor else 0.0
        return float(num)
    except ValueError:
        return 0.0


def parse_probe_json(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts the fields the join decision depends on out of an ffprobe JSON dump.

    Frame count prefers the container's ``nb_frames``; when the muxer did not
    record it, duration x fps is used and flagged as an estimate.
    """
    out: Dict[str, Any] = {
        "width": 0, "height": 0, "fps": 0.0, "frames": 0, "duration": 0.0,
        "frames_estimated": False, "has_audio": False, "sample_rate": 0,
        "vcodec": "", "acodec": "",
    }
    format_duration = _parse_rate((payload.get("format") or {}).get("duration"))

    for stream in payload.get("streams", []):
        kind = stream.get("codec_type")
        if kind == "video" and not out["vcodec"]:
            out["width"] = int(stream.get("width") or 0)
            out["height"] = int(stream.get("height") or 0)
            out["fps"] = _parse_rate(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))
            out["duration"] = _parse_rate(stream.get("duration")) or format_duration
            out["vcodec"] = str(stream.get("codec_name") or "")
            nb = stream.get("nb_frames")
            try:
                nb_frames = int(nb) if nb not in (None, "N/A", "") else 0
            except (TypeError, ValueError):
                nb_frames = 0
            if nb_frames > 0:
                out["frames"] = nb_frames
            elif out["duration"] > 0 and out["fps"] > 0:
                out["frames"] = int(round(out["duration"] * out["fps"]))
                out["frames_estimated"] = True
        elif kind == "audio" and not out["has_audio"]:
            out["has_audio"] = True
            out["acodec"] = str(stream.get("codec_name") or "")
            try:
                out["sample_rate"] = int(stream.get("sample_rate") or 0)
            except (TypeError, ValueError):
                out["sample_rate"] = 0
            out["duration"] = max(out["duration"], _parse_rate(stream.get("duration")))

    if out["duration"] <= 0:
        out["duration"] = format_duration
    return out


def probe_video_streams(path: str) -> Optional[Dict[str, Any]]:
    """Measures a video file's real stream parameters. None when ffprobe cannot read it."""
    ffprobe_bin = _find_ffprobe()
    if not ffprobe_bin or not os.path.isfile(path):
        return None
    try:
        proc = subprocess.run(
            [ffprobe_bin, "-v", "error", "-print_format", "json",
             "-show_streams", "-show_format", path],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            return None
        return parse_probe_json(json.loads(proc.stdout or "{}"))
    except Exception as exc:
        logger.debug("[Long Builder] ffprobe failed for '%s': %s", path, exc)
        return None


def cached_video_probe(path: str, video_file: str, entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return the card's complete probe cache when it still describes this file."""
    cached = entry.get("video_probe")
    if not isinstance(cached, dict):
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if (cached.get("file") != str(video_file or "")
            or cached.get("size") != int(stat.st_size)
            or cached.get("mtime") != int(stat.st_mtime)):
        return None
    keys = ("width", "height", "fps", "frames", "duration", "frames_estimated",
            "has_audio", "sample_rate", "vcodec", "acodec")
    if any(key not in cached for key in keys):
        return None
    return {key: cached[key] for key in keys}


def classify_join(samples: List[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """Decides whether every segment can be stream-copied into one file.

    The concat demuxer with ``-c copy`` only produces a playable film when the
    segments share width, height, frame rate, and an audio stream of the same
    sample rate. Anything else has to be re-encoded, and pretending otherwise is
    how a silent or stuttering long video slips out.
    """
    reasons: List[str] = []
    if len(samples) < 2:
        return True, reasons
    base = samples[0]
    for index, sample in enumerate(samples[1:], start=2):
        label = sample.get("label") or ("第 %d 段" % index)
        if (sample.get("width"), sample.get("height")) != (base.get("width"), base.get("height")):
            reasons.append("%s 分辨率 %sx%s 与首段 %sx%s 不同" % (
                label, sample.get("width"), sample.get("height"),
                base.get("width"), base.get("height")))
        if abs(float(sample.get("fps") or 0) - float(base.get("fps") or 0)) > 0.01:
            reasons.append("%s 帧率 %.3f 与首段 %.3f 不同" % (
                label, float(sample.get("fps") or 0), float(base.get("fps") or 0)))
        if sample.get("vcodec") and base.get("vcodec") \
                and sample.get("vcodec") != base.get("vcodec"):
            reasons.append("%s 视频编码 %s 与首段 %s 不同" % (
                label, sample.get("vcodec"), base.get("vcodec")))
        if bool(sample.get("has_audio")) != bool(base.get("has_audio")):
            reasons.append("%s 的音轨有无与首段不一致" % label)
        elif sample.get("has_audio") and sample.get("sample_rate") and base.get("sample_rate") \
                and sample["sample_rate"] != base["sample_rate"]:
            reasons.append("%s 音频采样率 %s 与首段 %s 不同" % (
                label, sample["sample_rate"], base["sample_rate"]))
    return not reasons, reasons


INITIAL_PARENT_TAG = "[INITIAL"


def is_initial_generation(parent_clip_id: Any) -> bool:
    """True when the card says it was generated with no context (a first shot).

    Both Pickers output '[INITIAL]' / '[INITIAL_GENERATION]' as their clip_id in
    initial mode, and the Saver keeps whatever was wired into parent_clip_id. Such
    a segment was never continued from another one, so it has no pinned frames at
    its head and its video is meant to be exactly as long as its latent.
    """
    return str(parent_clip_id or "").strip().upper().startswith(INITIAL_PARENT_TAG)


def seam_warnings(segments: List[Dict[str, Any]]) -> List[str]:
    """Flags segments whose archived video still contains the overlap frames.

    Continuation re-generates the pinned frames at the head of every segment, and
    the Trim node is what removes them. When a card was saved with the untrimmed
    frames, the long film repeats a beat at that join. The latent frame count and
    the measured video frame count are equal exactly in that case, which is the
    cheapest reliable signal - no frame decoding needed.

    Two segments sit outside that rule. The first one in the film has no seam in
    front of it. A card generated with no context (is_initial) has no pinned frames
    at its head either, wherever it ends up in the order, so equal frame counts
    there are simply what a first shot looks like - trimming it would cut real
    frames off the film.
    """
    warnings: List[str] = []
    for index, segment in enumerate(segments, start=1):
        if index == 1:
            continue  # the first shot has no overlap by definition
        if segment.get("is_initial"):
            continue  # generated with no context: there was never anything to trim
        latent = int(segment.get("latent_frames") or 0)
        video = int(segment.get("frames") or 0)
        if latent <= 0 or video <= 0 or segment.get("frames_estimated"):
            continue
        if video >= latent:
            warnings.append(
                "第 %d 段「%s」的视频有 %d 帧，没有少于 latent 的 %d 帧：接缝处的重复帧没有被裁掉，"
                "长片在这里会重复一小段画面。把 Trim 之后的 images/audio 接回 Saver 重新归档这一段，再拼一次。"
                % (index, segment.get("label") or "?", video, latent))
    return warnings


def concat_list_text(paths: List[str]) -> str:
    """Builds an ffmpeg concat list. Paths are forward-slashed and quote-escaped."""
    lines = ["ffconcat version 1.0"]
    for path in paths:
        escaped = path.replace("\\", "/").replace("'", "'\\''")
        lines.append("file '%s'" % escaped)
    return "\n".join(lines) + "\n"


def concat_videos(paths: List[str], output_path: str, mode: str,
                  fps: float = 24.0, has_audio: bool = False,
                  output_speed: float = 1.0) -> Tuple[str, str]:
    """Runs ffmpeg over the concat list and returns the applied join method.

    Independent AAC files each carry their own encoder priming packet. Blindly
    stream-copying them loses the per-file skip metadata and shifts video by one
    AAC frame. Compatible video therefore remains stream-copied while audio is
    decoded once and rebuilt on a continuous sample timeline.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise ValueError("h3_clipstream: 找不到 ffmpeg，无法拼接。请确认 ffmpeg 在 PATH 中（归档卡片视频时也用得到它）。")

    list_path = os.path.join(os.path.dirname(os.path.abspath(output_path)),
                             "_concat_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    with open(list_path, "w", encoding="utf-8") as stream:
        stream.write(concat_list_text(paths))

    try:
        base = [ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", list_path]
        if mode == JOIN_COPY and has_audio:
            cmd = [ffmpeg_bin, "-y", "-copyts", "-f", "concat", "-safe", "0",
                   "-i", list_path,
                   "-map", "0:v:0", "-map", "0:a:0?",
                   "-c:v", "copy",
                   "-af", "asetpts=N/SR/TB",
                   "-c:a", "aac", "-b:a", "192k",
                   "-avoid_negative_ts", "disabled",
                   "-movflags", "+faststart", output_path]
            join_method = "video_copy_audio_reencode"
        elif mode == JOIN_COPY:
            cmd = base + ["-c", "copy", "-movflags", "+faststart", output_path]
            join_method = "copy"
        else:
            cmd = base + ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
            if abs(float(output_speed) - 1.0) > 1e-9:
                cmd += ["-filter:v", "setpts=(PTS-STARTPTS)/%.8f,fps=%s"
                        % (float(output_speed), fps)]
            else:
                cmd += ["-r", str(fps)]
            cmd += ["-movflags", "+faststart"]
            if has_audio:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
                if abs(float(output_speed) - 1.0) > 1e-9:
                    cmd += ["-filter:a", "asetpts=PTS-STARTPTS," + atempo_filter(output_speed)]
                else:
                    cmd += ["-filter:a", "asetpts=PTS-STARTPTS"]
            cmd.append(output_path)
            join_method = "reencode"
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if proc.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
            tail = (proc.stderr or "").strip().splitlines()[-12:]
            raise ValueError("h3_clipstream: ffmpeg 拼接失败（退出码 %s）：%s"
                             % (proc.returncode, " | ".join(tail) or "ffmpeg 没有输出错误信息"))
        return join_method, (proc.stderr or "")
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass


def build_long_video(project_name: str,
                     exclude_clips: str = "",
                     clip_order: str = "",
                     variant_policy: str = VARIANT_PREFER_UP,
                     join_mode: str = JOIN_AUTO,
                     fps: float = 24.0,
                     output_name: str = "",
                     playback_speed: str = "1.0x",
                     playback_speed_custom: float = 1.0) -> Dict[str, Any]:
    """Joins a project's archived videos into one MP4, in the panel's card order.

    Returns a dict with path, filename, subfolder, total_frames, duration_seconds,
    segments, warnings, join_method and a human-readable report.
    """
    p_name = (project_name or "Default_Project").strip()
    source_speed = parse_playback_speed(playback_speed, playback_speed_custom)
    output_speed = 1.0 / source_speed
    output_fps = output_frame_rate(fps, source_speed)
    clips = list_bin_clips(p_name)
    chain, warnings = resolve_shot_order(clips, exclude_clips, clip_order)
    if not chain:
        raise ValueError("h3_clipstream: 项目「%s」里没有可拼接的镜头。%s" % (p_name, " ".join(warnings)))
    warnings.extend(numbering_gaps(clips))

    project_dir = get_project_dir(p_name)
    clips_by_id = {c.get("clip_id"): c for c in clips}
    segments: List[Dict[str, Any]] = []
    missing: List[str] = []
    for clip_id in chain:
        meta = clips_by_id.get(clip_id, {})
        label = "%s（%s）" % (meta.get("shot_tag") or clip_id, clip_id)
        variant, video_file, variant_meta = pick_variant(meta, variant_policy)
        video_path = os.path.join(project_dir, clip_id, video_file) if video_file else ""
        if not video_path or not os.path.isfile(video_path):
            missing.append("%s [%s]" % (label, variant) if variant else label)
            continue
        probe = cached_video_probe(video_path, video_file, meta) or probe_video_streams(video_path)
        if probe is None:
            raise ValueError("h3_clipstream: 读不到「%s」的视频参数（%s）。请确认 ffprobe 可用，"
                             "且该文件没有被其他程序占用。" % (label, video_path))
        segments.append({
            "clip_id": clip_id,
            "label": label,
            "variant": variant,
            "video_path": video_path,
            "latent_frames": int(variant_meta.get("frames") or meta.get("frames") or 0),
            "is_initial": is_initial_generation(meta.get("parent_clip_id")),
            **probe,
        })

    if missing:
        warnings.append("以下镜头没有归档视频，已跳过（在 Saver 里打开 save_video 才能归档）："
                        + "、".join(missing))

    if not segments:
        raise ValueError("h3_clipstream: 项目「%s」里没有任何一段带归档视频，拼不出成片。" % p_name)

    warnings.extend(seam_warnings(segments))

    can_copy, mismatch = classify_join(segments)
    if join_mode == JOIN_COPY and not can_copy:
        raise ValueError("h3_clipstream: 各段参数不一致，无损直拷会出坏片：" + "；".join(mismatch) +
                         "。请改用 auto 或 reencode。")
    if join_mode == JOIN_COPY and source_speed < 1.0:
        raise ValueError("h3_clipstream: 恢复原速必须重编码，copy 无损直拷无法改变播放速度。"
                         "请改用 auto 或 reencode，或把切片慢放倍率设为 1.0x。")
    if not can_copy:
        warnings.append("各段参数不一致，已改用重编码统一：" + "；".join(mismatch))

    mode = JOIN_COPY if can_copy else JOIN_REENCODE
    if join_mode == JOIN_REENCODE or source_speed < 1.0:
        mode = JOIN_REENCODE
    if mode == JOIN_COPY and any(segment.get("has_audio") for segment in segments):
        warnings.append("视频保持无损直拷；为消除分段 AAC 编码延迟，音频已归一化重编码。")

    slug = re.sub(r"[^0-9A-Za-z_-]+", "_", sanitize_project_name(p_name)) or "project"
    name = (output_name or "").strip().strip('"').strip("'")
    if not name:
        name = "%s_%02dshots_%s.mp4" % (slug, len(segments), datetime.now().strftime("%Y%m%d_%H%M%S"))
    if not name.lower().endswith(".mp4"):
        name += ".mp4"
    long_dir = get_long_dir(p_name)
    out_path = os.path.join(long_dir, name)
    subfolder = os.path.relpath(long_dir, get_output_root()).replace(os.sep, "/")

    join_method, _stderr = concat_videos(
        [segment["video_path"] for segment in segments], out_path, mode,
        fps=output_fps, has_audio=any(segment.get("has_audio") for segment in segments),
        output_speed=output_speed)

    source_frames = sum(int(segment.get("frames") or 0) for segment in segments)
    duration = sum(float(segment.get("duration") or 0.0)
                   for segment in segments) / output_speed
    total_frames = (source_frames if join_method in ("copy", "video_copy_audio_reencode")
                    else int(round(duration * output_fps)))
    final_probe = probe_video_streams(out_path)
    if final_probe and final_probe.get("frames"):
        total_frames = int(final_probe["frames"])
        duration = float(final_probe.get("duration") or duration)

    report = format_report(p_name, segments, out_path, join_method, total_frames, duration, warnings,
                           source_speed=source_speed, output_speed=output_speed,
                           base_fps=float(fps), output_fps=output_fps)
    logger.info("[Long Builder] '%s' -> '%s' (%d frames, %.2fs, %s)",
                p_name, out_path, total_frames, duration, join_method)
    return {
        "path": out_path,
        "filename": name,
        "subfolder": subfolder,
        "total_frames": total_frames,
        "duration_seconds": round(duration, 3),
        "segments": segments,
        "warnings": warnings,
        "join_method": join_method,
        "playback_speed": source_speed,
        "output_speed": output_speed,
        "base_fps": float(fps),
        "output_fps": output_fps,
        "report": report,
    }


def format_report(project_name: str, segments: List[Dict[str, Any]], output_path: str,
                  join_method: str, total_frames: int, duration: float,
                  warnings: List[str], source_speed: float = 1.0,
                  output_speed: float = 1.0, base_fps: float = 24.0,
                  output_fps: Optional[float] = None) -> str:
    """Renders the per-segment audit that the node returns as its report output."""
    lines = ["长视频拼接报告 · 项目「%s」" % project_name,
             "镜头顺序（%d 段）：" % len(segments)]
    for index, segment in enumerate(segments, start=1):
        variant = " [%s]" % segment["variant"] if segment.get("variant") else ""
        audio = "有声" if segment.get("has_audio") else "无声"
        lines.append("  %d. %s%s  %sx%s %.3ffps %d帧 %.2fs %s" % (
            index, segment.get("label") or "?", variant,
            segment.get("width"), segment.get("height"), float(segment.get("fps") or 0),
            int(segment.get("frames") or 0), float(segment.get("duration") or 0), audio))
    join_labels = {
        "copy": "无损直拷（未重编码）",
        "video_copy_audio_reencode": "视频无损直拷 + 音频时间轴归一化重编码",
        "reencode": "音视频重编码统一",
    }
    lines.append("拼接方式：%s" % join_labels.get(join_method, join_method))
    if source_speed < 1.0:
        lines.append("原速恢复：切片 %.2fx → 成片 %.4fx（音频 atempo 保音调）"
                     % (source_speed, output_speed))
        if output_fps is None:
            output_fps = output_frame_rate(base_fps, source_speed)
        lines.append("输出帧率：基准 %.3ffps ÷ 切片 %.2fx = %.3ffps（保留渲染帧）"
                     % (float(base_fps), source_speed, output_fps))
    lines.append("输出：%s  共 %d 帧 / %.2fs" % (output_path, total_frames, duration))
    if warnings:
        lines.append("注意：")
        for warning in warnings:
            lines.append("  - " + warning)
    return "\n".join(lines)
