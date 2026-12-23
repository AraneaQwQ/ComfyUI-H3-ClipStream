"""Engine for MiniMax H3 Clip Bin - Media Pool and Visual Asset Management.

Provides:
- Self-contained clip asset packaging (Latent, First/Tail keyframes, Preview composite, Metadata).
- Project indexing read from disk and thread-safe atomic writes.
- Lineage tracking (parent clip IDs) across multi-shot continuations.
- Zero-VAE-cost image frame loading and placeholder generation.
"""

import os
import json
import time
import glob
import logging
import math
import shutil
import subprocess
import wave
import tempfile
import threading
import inspect
from .asset_paths import checked_asset_dir
from functools import wraps
from dataclasses import dataclass, asdict, field
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple

import torch
try:
    import numpy as np
except ImportError:
    np = None
from PIL import Image, ImageDraw, ImageFont


try:
    from safetensors.torch import load_file as st_load, save_file as st_save
except ImportError:
    st_load = None
    st_save = None

logger = logging.getLogger("minimax_clip_bin")


_project_locks = {}
_project_locks_guard = threading.Lock()
# A rename holds two project locks at once, so it also needs one that no other
# operation takes: two renames swapping the same pair would deadlock otherwise.
_rename_lock = threading.Lock()


def project_locked(fn):
    """Serialize each project's read-modify-write operations within ComfyUI."""
    signature = inspect.signature(fn)

    @wraps(fn)
    def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        with _project_lock(bound.arguments["project_name"]):
            return fn(*args, **kwargs)
    return wrapped


def _project_lock(project_name: str) -> threading.RLock:
    """Returns the lock that serializes one project bin's read-modify-write work.

    The key is built without creating the folder. Resolving it through
    ``get_project_dir`` would leave an empty bin behind for every name that was only
    ever looked at, and would make "does this bin already exist?" unanswerable for
    create and delete.
    """
    key = os.path.normcase(os.path.realpath(
        os.path.join(get_base_bin_dir(), sanitize_project_name(project_name))))
    with _project_locks_guard:
        return _project_locks.setdefault(key, threading.RLock())


def atomic_write_json(path, data):
    """Publish a complete JSON file; preserve the old file on failure."""
    fd, tmp = tempfile.mkstemp(prefix=".json_", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


@dataclass
class ClipMeta:
    clip_id: str
    project_name: str = "Default_Project"
    shot_tag: str = "Shot 1"
    prompt: str = ""
    created_at: str = ""
    frames: int = 124
    duration_seconds: float = 5.16
    # "computed" (latent steps / fps estimate) or "probed" (measured from the real video file)
    duration_source: str = "computed"
    resolution: List[int] = field(default_factory=lambda: [1280, 720])
    fps: float = 24.0
    video_shape: List[int] = field(default_factory=lambda: [1, 16, 32, 88, 160])
    audio_shape: Optional[List[int]] = None
    parent_clip_id: Optional[str] = None
    associated_video_path: Optional[str] = None
    has_video: bool = False
    video_file: Optional[str] = None
    notes: Optional[str] = None


BIN_DIR_NAME = "h3-clipstream"
LEGACY_BIN_DIR_NAME = "minimax_h3_bins"
INDEX_NAME = ".bin_index.json"


def get_base_bin_dir() -> str:
    """Returns the base storage directory for all MiniMax Clip Bins.

    One-time auto-migration: if a legacy 'minimax_h3_bins' folder exists and the
    new one does not yet, it is renamed in place so existing projects keep working.
    """
    try:
        import folder_paths
        base_dir = folder_paths.get_output_directory()
    except Exception:
        base_dir = "output"
    bin_dir = os.path.join(base_dir, BIN_DIR_NAME)
    legacy_dir = os.path.join(base_dir, LEGACY_BIN_DIR_NAME)
    if not os.path.isdir(bin_dir) and os.path.isdir(legacy_dir):
        try:
            os.replace(legacy_dir, bin_dir)
            logger.info("[Clip Bin] Migrated legacy storage folder '%s' -> '%s'",
                        LEGACY_BIN_DIR_NAME, BIN_DIR_NAME)
        except Exception as e:
            logger.warning("[Clip Bin] Could not auto-migrate '%s' to '%s': %s "
                           "(move the folder manually if your projects seem missing)",
                           legacy_dir, bin_dir, e)
    elif os.path.isdir(bin_dir) and os.path.isdir(legacy_dir):
        logger.warning("[Clip Bin] Both '%s' and legacy '%s' exist; using '%s'. "
                       "Merge the legacy folder manually if needed.",
                       BIN_DIR_NAME, LEGACY_BIN_DIR_NAME, BIN_DIR_NAME)
    os.makedirs(bin_dir, exist_ok=True)
    return bin_dir


def sanitize_project_name(project_name: str) -> str:
    """Maps a user-typed project name onto its single safe folder name."""
    safe_name = "".join(c for c in (project_name or "Default_Project") if c.isalnum() or c in ("_", "-", " ")).strip()
    return safe_name or "Default_Project"


def _project_dir_for(project_name: str) -> str:
    """The folder a project name maps to, without creating it."""
    return os.path.join(get_base_bin_dir(), sanitize_project_name(project_name))


def get_project_dir(project_name: str) -> str:
    """Returns and ensures the path for a given project bin."""
    p_dir = _project_dir_for(project_name)
    os.makedirs(p_dir, exist_ok=True)
    return p_dir


def existing_project_dir(project_name: Any) -> str:
    """Return an existing project folder without creating it."""
    path = _project_dir_for(project_name)
    if not os.path.isdir(path):
        raise FileNotFoundError("项目目录不存在，请先保存至少一张卡片。")
    return path


def list_projects() -> List[str]:
    """Lists all available project bin names."""
    base_dir = get_base_bin_dir()
    if not os.path.exists(base_dir):
        return ["Default_Project"]
    projects = []
    for item in sorted(os.listdir(base_dir)):
        item_path = os.path.join(base_dir, item)
        if os.path.isdir(item_path) and not item.startswith("."):
            projects.append(item)
    if not projects:
        projects = ["Default_Project"]
    return projects


MAX_PROJECT_NAME_LENGTH = 80


def create_project(project_name: str) -> Dict[str, Any]:
    """Creates an empty project bin, or confirms an existing one, and reports the name.

    The Picker offers this so a new story starts in a folder chosen on purpose rather
    than whatever name the first Saver happened to be left with. Creating is
    idempotent - an existing name is selected, not duplicated - and the name returned
    is the sanitized one the folder really uses, so the UI can never drift from disk.

    Not decorated with ``project_locked``: that decorator resolves the project through
    ``get_project_dir``, which creates the folder as a side effect, and then "did this
    name already exist?" can never be answered. The index write stays serialized
    inside ``load_project_index``, and two concurrent creates of the same name are
    harmless either way.
    """
    typed = str(project_name or "").strip()
    if not any(c.isalnum() for c in typed):
        raise ValueError("h3_clipstream: 项目名称里至少要有一个字母或数字（例如「科幻短片 01」）。")
    safe_name = sanitize_project_name(typed)
    if len(safe_name) > MAX_PROJECT_NAME_LENGTH:
        raise ValueError("h3_clipstream: 项目名称太长，请控制在 %d 个字符以内。" % MAX_PROJECT_NAME_LENGTH)
    existed = os.path.isdir(os.path.join(get_base_bin_dir(), safe_name))
    index = load_project_index(safe_name)
    logger.info("[Clip Bin] %s project bin '%s'", "Reusing existing" if existed else "Created", safe_name)
    return {"name": safe_name, "created": not existed, "clips": len(index.get("clips", []))}


def delete_project(project_name: str, confirm: str = "") -> Dict[str, Any]:
    """Deletes a whole project bin: every card, thumbnail and archived video inside it.

    This is the mirror of ``create_project`` - same name rules, and the name that
    reaches the disk is the sanitized one. ``confirm`` has to repeat that name, which
    stops a panel left open on another bin from emptying the wrong folder when the
    user switched bins in a second tab. The bin lock is held so a shot cannot be
    saved into a folder that is being removed underneath it.

    Not decorated with ``project_locked`` for the same reason as ``create_project``:
    the decorator resolves the project through ``get_project_dir``, which would
    recreate the folder it is about to delete.
    """
    typed = str(project_name or "").strip()
    if not any(c.isalnum() for c in typed):
        raise ValueError("h3_clipstream: 项目名称里至少要有一个字母或数字。")
    safe_name = sanitize_project_name(typed)
    if str(confirm or "").strip() != safe_name:
        raise ValueError("h3_clipstream: 请先确认要删除的项目名称，再按删除。")
    with _project_lock(safe_name):
        base_dir = os.path.realpath(get_base_bin_dir())
        target = os.path.realpath(os.path.join(base_dir, safe_name))
        if target == base_dir or os.path.dirname(target) != base_dir:
            raise ValueError("h3_clipstream: 项目名称无效，只能删除素材库内的项目文件夹。")
        if not os.path.isdir(target):
            return {"name": safe_name, "deleted": False, "clips": 0}
        cards = len(load_project_index(safe_name).get("clips", []))
        shutil.rmtree(target)
    logger.info("[Clip Bin] Deleted project bin '%s' (%d cards)", safe_name, cards)
    return {"name": safe_name, "deleted": True, "clips": cards}


def rename_project(project_name: str, new_name: str) -> Dict[str, Any]:
    """Renames one project bin, moving its folder and rewriting the index name.

    The whole folder moves, so covers, previews and clip bundles keep their relative
    paths without being touched. An existing name is never overwritten: two stories
    merged into one folder could not be told apart afterwards. A failed index rewrite
    moves the folder back, because a folder without a name is worse than a refusal.
    """
    old = sanitize_project_name(str(project_name or "").strip())
    typed = str(new_name or "").strip()
    if not any(c.isalnum() for c in typed):
        raise ValueError("h3_clipstream: 项目名称里至少要有一个字母或数字（例如「科幻短片 01」）。")
    new = sanitize_project_name(typed)
    if len(new) > MAX_PROJECT_NAME_LENGTH:
        raise ValueError("h3_clipstream: 项目名称太长，请控制在 %d 个字符以内。" % MAX_PROJECT_NAME_LENGTH)
    if old == new:
        return {"old": old, "name": new, "renamed": False}

    with _rename_lock, _project_lock(old), _project_lock(new):
        base_dir = os.path.realpath(get_base_bin_dir())
        old_dir = _project_dir_for(old)
        new_dir = _project_dir_for(new)
        if os.path.dirname(os.path.realpath(old_dir)) != base_dir:
            raise ValueError("h3_clipstream: 项目名称无效，只能重命名素材库内的项目文件夹。")
        if not os.path.isdir(old_dir):
            raise ValueError("项目「%s」不存在。" % old)
        if os.path.exists(new_dir):
            raise ValueError("项目「%s」已存在，请换一个名字。" % new)
        shutil.move(old_dir, new_dir)
        try:
            index_path = os.path.join(new_dir, INDEX_NAME)
            if os.path.isfile(index_path):
                with open(index_path, "r", encoding="utf-8") as stream:
                    index = json.load(stream)
                index["project_name"] = new
                index["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                atomic_write_json(index_path, index)
            else:
                rebuild_project_index(new)
        except Exception:
            shutil.move(new_dir, old_dir)
            raise
    logger.info("[Clip Bin] Renamed project bin '%s' -> '%s'", old, new)
    return {"old": old, "name": new, "renamed": True}


def _get_index_path(project_name: str) -> str:
    return os.path.join(get_project_dir(project_name), INDEX_NAME)


@project_locked
def load_project_index(project_name: str) -> Dict[str, Any]:
    """Loads the project index, auto-rebuilding if missing or corrupted."""
    idx_path = _get_index_path(project_name)
    if os.path.isfile(idx_path):
        try:
            with open(idx_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "clips" in data:
                    return data
        except Exception as e:
            logger.warning("[Clip Bin] Corrupted index for '%s', rebuilding: %s", project_name, e)

    # Rebuild from clip directories
    return rebuild_project_index(project_name)


def clip_folder_fingerprint(project_name: str, clip_id: str):
    """Returns a stable token for one clip folder's files, or None if unreadable.

    Pickers use this together with the resolved clip_id for their cache key.
    File names, sizes and mtime_ns are included so editing or overwriting a saved
    card invalidates the cache, while adding an unrelated card does not.
    """
    try:
        clip_dir = os.path.join(get_project_dir(project_name), clip_id)
        entries = []
        with os.scandir(clip_dir) as it:
            for entry in it:
                if entry.is_file():
                    st = entry.stat()
                    entries.append((entry.name, st.st_size, st.st_mtime_ns))
        entries.sort()
        return tuple(entries)
    except OSError:
        return None


@project_locked
def save_project_index(project_name: str, index_data: Dict[str, Any]) -> None:
    """Saves project index atomically; the previous file is preserved on failure."""
    idx_path = _get_index_path(project_name)
    try:
        atomic_write_json(idx_path, index_data)
    except Exception as e:
        logger.error("[Clip Bin] Failed to save index for '%s': %s", project_name, e)
        raise


@project_locked
def rebuild_project_index(project_name: str) -> Dict[str, Any]:
    """Scans all subdirectories in a project directory and builds an updated index."""
    p_dir = get_project_dir(project_name)
    clips = []
    if os.path.exists(p_dir):
        for entry in os.listdir(p_dir):
            entry_path = os.path.join(p_dir, entry)
            if os.path.isdir(entry_path):
                meta_path = os.path.join(entry_path, "meta.json")
                if os.path.isfile(meta_path):
                    try:
                        with open(meta_path, "r", encoding="utf-8") as f:
                            meta = json.load(f)
                        # Reject non-video extensions (e.g. video.png)
                        curr_v = str(meta.get("video_file", "")).lower()
                        if curr_v.endswith(NON_VIDEO_EXTENSIONS) or not curr_v.endswith(VIDEO_EXTENSIONS):
                            meta["has_video"] = False
                            meta["video_file"] = None

                        # Clean up bogus video.png if present
                        bogus_png = os.path.join(entry_path, "video.png")
                        if os.path.isfile(bogus_png):
                            try:
                                os.remove(bogus_png)
                            except Exception:
                                pass

                        # Check for existing video file
                        if not meta.get("has_video"):
                            for vid_candidate in ["video.mp4", "video.webm"]:
                                if os.path.isfile(os.path.join(entry_path, vid_candidate)):
                                    meta["has_video"] = True
                                    meta["video_file"] = vid_candidate
                                    break
                            if not meta.get("has_video"):
                                for f_name in os.listdir(entry_path):
                                    if f_name.lower().endswith(VIDEO_EXTENSIONS):
                                        meta["has_video"] = True
                                        meta["video_file"] = f_name
                                        break

                        # Auto-heal: if no video in clip dir, try to restore from associated_video_path
                        if not meta.get("has_video") and meta.get("associated_video_path"):
                            src_v = resolve_source_video_path(meta.get("associated_video_path"))
                            if src_v and os.path.isfile(src_v):
                                ext = os.path.splitext(src_v)[1].lower()
                                if ext in VIDEO_EXTENSIONS:
                                    dest_v = os.path.join(entry_path, f"video{ext}")
                                    try:
                                        shutil.copy2(src_v, dest_v)
                                        meta["has_video"] = True
                                        meta["video_file"] = f"video{ext}"
                                        meta["associated_video_path"] = os.path.basename(src_v)
                                        with open(meta_path, "w", encoding="utf-8") as mf:
                                            json.dump(meta, mf, indent=2, ensure_ascii=False)
                                    except Exception:
                                        pass

                        clips.append(meta)
                    except Exception:
                        pass
    # Sort descending by creation date and unique clip_id
    clips.sort(key=lambda c: (c.get("created_at", ""), c.get("clip_id", "")), reverse=True)
    index_data = {

        "project_name": project_name,
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_clips": len(clips),
        "clips": clips
    }
    save_project_index(project_name, index_data)
    return index_data


@project_locked
def upsert_clip_into_index(project_name: str, meta_dict: Dict[str, Any]) -> None:
    """Atomically inserts (or refreshes) a clip entry at the front of the project index."""
    idx = load_project_index(project_name)
    clips = [c for c in idx.get("clips", []) if c.get("clip_id") != meta_dict.get("clip_id")]
    clips.insert(0, meta_dict)
    idx["clips"] = clips
    idx["total_clips"] = len(clips)
    idx["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_project_index(project_name, idx)


@project_locked
def delete_clip_asset(project_name: str, clip_id: str) -> bool:
    """Remove exactly one archived clip, including both variants; never its source video."""
    directory = checked_asset_dir(get_base_bin_dir(), get_project_dir(project_name), clip_id)
    idx = load_project_index(project_name)
    if not any(c.get("clip_id") == clip_id for c in idx.get("clips", [])):
        return False
    previous = dict(idx)
    idx["clips"] = [c for c in idx.get("clips", []) if c.get("clip_id") != clip_id]
    idx["total_clips"] = len(idx["clips"])
    idx["last_updated"] = datetime.now().isoformat()
    save_project_index(project_name, idx)
    try:
        if os.path.exists(directory):
            shutil.rmtree(directory)
    except OSError:
        save_project_index(project_name, previous)
        raise
    return True


def tensor_to_pil(tensor_img: torch.Tensor) -> Image.Image:
    """Converts a [H, W, C] or [1, H, W, C] float32 tensor (0.0~1.0) to PIL Image."""
    if tensor_img.ndim == 4:
        tensor_img = tensor_img[0]
    if tensor_img.ndim == 3 and tensor_img.shape[0] in (1, 3, 4) and tensor_img.shape[2] not in (1, 3, 4):
        tensor_img = tensor_img.permute(1, 2, 0)
    H, W = tensor_img.shape[0], tensor_img.shape[1]
    byte_tensor = tensor_img.detach().clamp(0, 1).mul(255).to(torch.uint8).contiguous().cpu()
    if np is not None:
        return Image.fromarray(byte_tensor.numpy())
    else:
        return Image.frombytes("RGB", (W, H), bytes(bytearray(byte_tensor.view(-1).tolist())))


def pil_to_tensor(pil_img: Image.Image) -> torch.Tensor:
    """Converts a PIL Image to [1, H, W, 3] float32 torch.Tensor in range 0.0~1.0."""
    rgb = pil_img.convert("RGB")
    raw_bytes = bytearray(rgb.tobytes())
    tensor = torch.frombuffer(raw_bytes, dtype=torch.uint8).clone().view(rgb.height, rgb.width, 3).to(torch.float32) / 255.0
    return tensor.unsqueeze(0)



def create_placeholder_card(title: str, subtitle: str, width: int = 640, height: int = 360) -> Image.Image:
    """Generates a clean visual card placeholder if no raw decoded images are provided."""
    img = Image.new("RGB", (width, height), color=(26, 28, 35))
    draw = ImageDraw.Draw(img)
    # Border
    draw.rectangle([4, 4, width - 5, height - 5], outline=(55, 65, 81), width=2)
    # Text
    draw.text((30, 40), "MiniMax H3 Clip Bin", fill=(147, 197, 253))
    draw.text((30, 80), title, fill=(243, 244, 246))
    draw.text((30, 130), subtitle, fill=(156, 163, 175))
    draw.text((30, height - 50), "Safe Native DiT Prefix State Preserved", fill=(75, 85, 99))
    return img


def create_side_by_side_preview(first_img: Image.Image, tail_img: Image.Image) -> Image.Image:
    """Combines first and tail keyframes into a stylish side-by-side composite preview."""
    target_h = 360
    # Resize keeping aspect ratio
    w1 = int(first_img.width * (target_h / first_img.height))
    w2 = int(tail_img.width * (target_h / tail_img.height))
    im1 = first_img.resize((w1, target_h), Image.Resampling.BILINEAR)
    im2 = tail_img.resize((w2, target_h), Image.Resampling.BILINEAR)

    composite = Image.new("RGB", (w1 + w2 + 8, target_h + 36), color=(20, 22, 28))
    composite.paste(im1, (0, 0))
    composite.paste(im2, (w1 + 8, 0))

    draw = ImageDraw.Draw(composite)
    # Separator line
    draw.line([(w1 + 4, 0), (w1 + 4, target_h)], fill=(40, 45, 55), width=2)
    # Bottom labels
    draw.text((12, target_h + 8), "Start / Anchor Frame", fill=(147, 197, 253))
    draw.text((w1 + 16, target_h + 8), "Next Handover Tail Frame", fill=(167, 243, 208))
    return composite


VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".flv", ".gif")
NON_VIDEO_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".json", ".txt", ".safetensors")


def resolve_source_video_path(val: Any) -> Optional[str]:
    """Resolves an existing video file path from VHS format, direct path, or ComfyUI output directory."""
    if val is None:
        return None

    output_dir = "output"
    temp_dir = "temp"
    try:
        import folder_paths
        if hasattr(folder_paths, "get_output_directory"):
            output_dir = folder_paths.get_output_directory()
        if hasattr(folder_paths, "get_temp_directory"):
            temp_dir = folder_paths.get_temp_directory()
    except Exception:
        pass

    raw_candidates = []

    def _collect(v: Any, prefix: str = ""):
        if v is None:
            return
        if isinstance(v, (list, tuple)):
            # Check for VHS pair: [subfolder, [files...]]
            if len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], (list, tuple)):
                sub = v[0].strip()
                for item in v[1]:
                    _collect(item, prefix=sub)
            else:
                for item in v:
                    _collect(item, prefix=prefix)
        else:
            s = str(v).strip().strip('"').strip("'")
            if s and s.lower() not in ("true", "false", "none"):
                if prefix:
                    raw_candidates.append(os.path.join(prefix, s))
                raw_candidates.append(s)

    _collect(val)

    # Separate candidates: prioritized video files vs derived candidates from image stems
    video_candidates = []
    derived_candidates = []

    for c in raw_candidates:
        c_lower = c.lower()
        if c_lower.endswith(VIDEO_EXTENSIONS):
            video_candidates.append(c)
        elif c_lower.endswith(NON_VIDEO_EXTENSIONS):
            # VHS sometimes outputs companion image first: e.g. h3_00024.png -> search h3_00024.mp4 / h3_00024-audio.mp4
            stem, _ = os.path.splitext(c)
            for ext in [".mp4", "-audio.mp4", ".webm", ".mov"]:
                derived_candidates.append(stem + ext)
        else:
            for ext in [".mp4", "-audio.mp4", ".webm"]:
                derived_candidates.append(c + ext)

    search_list = video_candidates + derived_candidates

    for c in search_list:
        # 1. Direct path
        if os.path.isfile(c) and c.lower().endswith(VIDEO_EXTENSIONS):
            return os.path.abspath(c)
        # 2. Under ComfyUI output directory
        p = os.path.join(output_dir, c)
        if os.path.isfile(p) and p.lower().endswith(VIDEO_EXTENSIONS):
            return os.path.abspath(p)
        # 3. Under ComfyUI temp directory
        p = os.path.join(temp_dir, c)
        if os.path.isfile(p) and p.lower().endswith(VIDEO_EXTENSIONS):
            return os.path.abspath(p)
        # 4. Under common dirs
        for base in ["output", "temp", "."]:
            p = os.path.join(base, c)
            if os.path.isfile(p) and p.lower().endswith(VIDEO_EXTENSIONS):
                return os.path.abspath(p)

    return None


_ffprobe_bin_cache: Optional[str] = None


def _find_ffprobe() -> Optional[str]:
    """Locates the ffprobe executable (PATH first, then next to ffmpeg)."""
    global _ffprobe_bin_cache
    if _ffprobe_bin_cache is not None:
        return _ffprobe_bin_cache or None
    cand = shutil.which("ffprobe")
    if not cand:
        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin:
            name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
            maybe = os.path.join(os.path.dirname(ffmpeg_bin), name)
            if os.path.isfile(maybe):
                cand = maybe
    _ffprobe_bin_cache = cand or ""
    return cand or None


def probe_video_duration(video_path: str) -> Optional[float]:
    """Measures a media file's actual duration in seconds via ffprobe.

    This is the ground truth for card display: the archived MP4 may differ from
    the latent-derived estimate (different encoder fps, audio-truncated length,
    ...). Returns None when ffprobe is unavailable or the probe fails, so callers
    keep their computed fallback.
    """
    if not video_path or not os.path.isfile(video_path):
        return None
    ffprobe_bin = _find_ffprobe()
    if not ffprobe_bin:
        return None
    try:
        proc = subprocess.run(
            [ffprobe_bin, "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1",
             video_path],
            capture_output=True, text=True, timeout=20,
        )
        if proc.returncode != 0:
            return None
        val = (proc.stdout or "").strip()
        duration = float(val)
        return duration if duration > 0 else None
    except Exception as e:
        logger.debug("[Clip Bin] ffprobe duration probe failed for '%s': %s", video_path, e)
        return None


def probe_video_frame_count(video_path: str) -> Optional[int]:
    """Reads an MP4 frame count via ffprobe when it is available.

    The image batch is authoritative for auto-encoded Clip Bin MP4s. A
    duration-only probe cannot detect a one-frame truncation hidden by AAC
    encoder padding, so successful encoding is verified against the input. The
    muxer's ``nb_frames`` metadata is constant-time; decoding is only a fallback
    for containers that omit it.
    """
    if not video_path or not os.path.isfile(video_path):
        return None
    ffprobe_bin = _find_ffprobe()
    if not ffprobe_bin:
        return None
    try:
        proc = subprocess.run(
            [ffprobe_bin, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=nb_frames",
             "-of", "default=noprint_wrappers=1:nokey=0", video_path],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            return None
        values = {}
        for line in (proc.stdout or "").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
        value = values.get("nb_frames")
        if value and value not in ("N/A", "0"):
            return int(value)

        proc = subprocess.run(
            [ffprobe_bin, "-v", "error", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_frames",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode == 0:
            value = (proc.stdout or "").strip()
            if value and value not in ("N/A", "0"):
                return int(value)
    except Exception as e:
        logger.debug("[Clip Bin] ffprobe frame-count probe failed for '%s': %s", video_path, e)
    return None


MP4_CHUNK_FRAMES = 8


def _raw_video_chunks(images: torch.Tensor):
    for start in range(0, int(images.shape[0]), MP4_CHUNK_FRAMES):
        chunk = images[start:start + MP4_CHUNK_FRAMES]
        yield (chunk.detach().clamp(0, 1).mul(255).to(torch.uint8)
               .contiguous().cpu().numpy().tobytes())


def encode_images_to_mp4(
    images: torch.Tensor,
    output_mp4_path: str,
    fps: float = 24.0,
    audio_dict: Optional[Dict[str, Any]] = None,
) -> bool:
    """Encodes a [N, H, W, 3] float32 image batch into MP4 with optional audio using ffmpeg."""
    if images is None or not isinstance(images, torch.Tensor) or images.ndim != 4 or len(images) == 0:
        return False

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        logger.warning("[Clip Bin] ffmpeg executable not found in PATH; skipping video encoding.")
        return False

    N, H, W = images.shape[0], images.shape[1], images.shape[2]
    try:
        fps_value = float(fps)
    except (TypeError, ValueError):
        fps_value = 0.0
    if not math.isfinite(fps_value) or fps_value <= 0:
        logger.warning("[Clip Bin] Invalid fps for video encoding: %r", fps)
        return False
    target_duration = N / fps_value
    target_duration_text = "%.12f" % target_duration
    # ffmpeg requires even dimensions for H.264
    if W % 2 != 0 or H % 2 != 0:
        W = W - (W % 2)
        H = H - (H % 2)
        images = images[:, :H, :W, :]

    temp_wav_path = None
    audio_prepared = False
    cmd = [
        ffmpeg_bin, "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-s", f"{W}x{H}",
        "-pix_fmt", "rgb24",
        "-r", str(fps_value),
        "-i", "-",
    ]

    if audio_dict is not None and isinstance(audio_dict, dict) and "waveform" in audio_dict:
        try:
            wf = audio_dict["waveform"]
            sr = int(audio_dict.get("sample_rate", 32000))
            if isinstance(wf, torch.Tensor) and wf.ndim >= 2:
                if wf.ndim == 3:
                    wf = wf[0]
                channels = wf.shape[0]
                wf_pcm = wf.clamp(-1, 1).mul(32767).to(torch.int16).t().contiguous().cpu()
                audio_bytes = wf_pcm.numpy().tobytes()  # fast C-level copy; bytes(storage) is a per-byte Python loop on torch>=2.12

                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_f:
                    temp_wav_path = tmp_f.name
                with wave.open(temp_wav_path, "wb") as wav_file:
                    wav_file.setnchannels(channels)
                    wav_file.setsampwidth(2)
                    wav_file.setframerate(sr)
                    wav_file.writeframes(audio_bytes)

                cmd.extend(["-i", temp_wav_path])
                audio_prepared = True
        except Exception as e:
            logger.warning("[Clip Bin] Audio preparation failed for video encoding: %s", e)
            if temp_wav_path and os.path.exists(temp_wav_path):
                try:
                    os.remove(temp_wav_path)
                except Exception:
                    pass
            temp_wav_path = None

    cmd.extend(["-map", "0:v:0"])
    if audio_prepared:
        # H3 audio can end a fraction of one sample before the video boundary.
        # ffmpeg -shortest then removes the final video frame. Keep the image
        # batch authoritative and normalize audio to the exact frame timeline.
        cmd.extend([
            "-map", "1:a:0",
            "-af", ("apad=whole_dur=%s,atrim=duration=%s,asetpts=N/SR/TB"
                    % (target_duration_text, target_duration_text)),
            "-c:a", "aac", "-b:a", "192k",
        ])

    cmd.extend([
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-frames:v", str(N),
        "-movflags", "+faststart",
        output_mp4_path
    ])

    proc = None
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for raw_bytes in _raw_video_chunks(images):
                proc.stdin.write(raw_bytes)
        finally:
            proc.stdin.close()
        returncode = proc.wait()
        success = returncode == 0 and os.path.isfile(output_mp4_path) and os.path.getsize(output_mp4_path) > 0
        if success:
            actual_frames = probe_video_frame_count(output_mp4_path)
            if actual_frames is not None and actual_frames != N:
                logger.warning(
                    "[Clip Bin] Encoded video frame mismatch for '%s': expected %s, got %s",
                    output_mp4_path, N, actual_frames,
                )
                try:
                    os.remove(output_mp4_path)
                except OSError:
                    pass
                return False
            logger.info("[Clip Bin] Successfully encoded video asset to '%s' (%s frames, %.2fs)",
                        output_mp4_path, N, target_duration)
        else:
            logger.warning("[Clip Bin] ffmpeg video encoding returned code %s", returncode)
        return success
    except Exception as e:
        logger.warning("[Clip Bin] Exception during ffmpeg encoding: %s", e)
        return False
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if temp_wav_path and os.path.exists(temp_wav_path):
            try:
                os.remove(temp_wav_path)
            except Exception:
                pass


@project_locked
def save_clip_asset(
    video_tensor: torch.Tensor,
    audio_tensor: Optional[torch.Tensor],
    images: Optional[torch.Tensor],
    project_name: str = "Default_Project",
    shot_tag: str = "Shot 1",
    prompt: str = "",
    parent_clip_id: Optional[str] = None,
    associated_video_path: Optional[str] = None,
    raw_video_source: Any = None,
    audio_dict: Optional[Dict[str, Any]] = None,
    save_video: bool = True,
    fps: float = 24.0,
) -> Tuple[ClipMeta, str, Image.Image]:
    """Packages and persists a complete MiniMax Clip Bin asset.
    
    Returns:
        (ClipMeta, clip_dir_path, preview_pil_image)
    """
    now_dt = datetime.now()
    timestamp_str = now_dt.strftime("%Y%m%d_%H%M%S_%f")
    time_display = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    # Clean shot_tag for directory slug
    tag_slug = "".join(c for c in shot_tag if c.isalnum() or c in ("_", "-")).strip() or "Shot"
    clip_id = f"clip_{timestamp_str}_{tag_slug}"

    project_dir = get_project_dir(project_name)
    clip_dir = os.path.join(project_dir, clip_id)
    os.makedirs(clip_dir, exist_ok=True)

    # 1. Save unified AV Latent
    latent_file = os.path.join(clip_dir, "latent.safetensors")
    video_cpu = video_tensor.detach().cpu().contiguous()
    audio_cpu = audio_tensor.detach().cpu().contiguous() if audio_tensor is not None else None

    # Frame count calculation (MiniMax H3 VAE temporal grid: steps to frames)
    from ._shared import latent_steps_to_pixel_frames
    frame_count = latent_steps_to_pixel_frames(video_cpu.shape[2])
    duration = round(frame_count / float(fps), 2)

    tensors = {"video": video_cpu}
    if audio_cpu is not None:
        tensors["audio"] = audio_cpu

    meta_obj = ClipMeta(
        clip_id=clip_id,
        project_name=project_name,
        shot_tag=shot_tag,
        prompt=prompt,
        created_at=time_display,
        frames=frame_count,
        duration_seconds=duration,
        resolution=[video_cpu.shape[4] * 8, video_cpu.shape[3] * 8],  # Approximate pixel WxH
        fps=fps,
        video_shape=list(video_cpu.shape),
        audio_shape=list(audio_cpu.shape) if audio_cpu is not None else None,
        parent_clip_id=parent_clip_id if parent_clip_id else None,
        associated_video_path=associated_video_path
    )

    if st_save is not None:
        st_save(
            tensors,
            latent_file,
            metadata={
                "clip_id": clip_id,
                "project_name": project_name,
                "shot_tag": shot_tag,
                "frame_count": str(frame_count),
                "created_at": time_display,
            }
        )
    else:
        torch.save(tensors, latent_file)

    # 2. Extract and save First Frame & Tail Frame
    first_path = os.path.join(clip_dir, "first_frame.png")
    tail_path = os.path.join(clip_dir, "tail_frame.png")
    preview_path = os.path.join(clip_dir, "preview.png")

    if images is not None and isinstance(images, torch.Tensor) and images.ndim == 4 and len(images) > 0:
        first_pil = tensor_to_pil(images[0])
        tail_pil = tensor_to_pil(images[-1])
        first_pil.save(first_path, "PNG")
        tail_pil.save(tail_path, "PNG")
        preview_pil = create_side_by_side_preview(first_pil, tail_pil)
        preview_pil.save(preview_path, "PNG")
    else:
        first_pil = create_placeholder_card(f"Start Frame: {shot_tag}", f"{frame_count} frames | {duration}s")
        tail_pil = create_placeholder_card(f"Tail Frame: {shot_tag}", f"Ready for Next Clip Handover")
        first_pil.save(first_path, "PNG")
        tail_pil.save(tail_path, "PNG")
        preview_pil = create_side_by_side_preview(first_pil, tail_pil)
        preview_pil.save(preview_path, "PNG")

    # 3. Video Asset Archiving
    video_saved = False
    saved_video_filename = None

    if save_video:
        # Check source video provided (e.g. from VHS_VideoCombine or path)
        video_src_input = raw_video_source if raw_video_source is not None and str(raw_video_source).strip() else associated_video_path
        src_video = resolve_source_video_path(video_src_input)
        if src_video and os.path.isfile(src_video):
            ext = os.path.splitext(src_video)[1].lower()
            if ext in VIDEO_EXTENSIONS:
                dest_video = os.path.join(clip_dir, f"video{ext}")
                try:
                    shutil.copy2(src_video, dest_video)
                    video_saved = True
                    saved_video_filename = f"video{ext}"
                    meta_obj.associated_video_path = os.path.basename(src_video)
                    logger.info("[Clip Bin] Archived source video from '%s' into '%s'", src_video, dest_video)
                except Exception as e:
                    logger.warning("[Clip Bin] Failed to copy source video from '%s': %s", src_video, e)

        # If no source video, but images provided, auto-encode with ffmpeg
        if not video_saved and images is not None:
            dest_video = os.path.join(clip_dir, "video.mp4")
            if encode_images_to_mp4(images, dest_video, fps=fps, audio_dict=audio_dict):
                video_saved = True
                saved_video_filename = "video.mp4"

        # Remove any lingering invalid video.png from clip_dir if present
        bogus_png = os.path.join(clip_dir, "video.png")
        if os.path.isfile(bogus_png):
            try:
                os.remove(bogus_png)
            except Exception:
                pass

    meta_obj.has_video = video_saved
    meta_obj.video_file = saved_video_filename

    # 3b. Measure the archived video's real duration (ground truth for card display)
    if video_saved and saved_video_filename:
        probed = probe_video_duration(os.path.join(clip_dir, saved_video_filename))
        if probed is not None:
            meta_obj.duration_seconds = round(probed, 2)
            meta_obj.duration_source = "probed"

    # 4. Save meta.json
    meta_json_path = os.path.join(clip_dir, "meta.json")
    with open(meta_json_path, "w", encoding="utf-8") as f:
        json.dump(asdict(meta_obj), f, indent=2, ensure_ascii=False)

    # 4. Update project index (atomic under the per-project lock)
    upsert_clip_into_index(project_name, asdict(meta_obj))

    logger.info("[Clip Bin] Successfully stored asset '%s' in project '%s' (%s frames)",
                clip_id, project_name, frame_count)
    return meta_obj, clip_dir, preview_pil


def clip_asset_kind(clip_dir: str) -> str:
    """Identify a Saver format by its latent files; mixed folders are ambiguous."""
    single = os.path.isfile(os.path.join(clip_dir, "latent.safetensors"))
    dual = any(os.path.isfile(os.path.join(clip_dir, f"latent_{v}.safetensors"))
               for v in ("一采", "二采"))
    if single == dual:
        return ""
    return "single" if single else "dual"


def require_clip_kind(clip_dir: str, asset_kind: str) -> None:
    if clip_asset_kind(clip_dir) != asset_kind:
        saver = "普通 Clip Bin Saver" if asset_kind == "single" else "Dual Clip Saver"
        raise ValueError(f"此 Picker 只能读取{saver}保存的素材；卡片类型不匹配或 latent 文件缺失。")


def filter_clips_by_kind(project_name: str, clips: list, asset_kind: str = "") -> list:
    """Filter without rewriting the shared project index used by the Long Builder."""
    if not asset_kind:
        return clips
    if asset_kind not in ("single", "dual"):
        raise ValueError("asset_kind must be single or dual")
    project_dir = get_project_dir(project_name)
    return [c for c in clips if isinstance(c, dict) and c.get("clip_id")
            and clip_asset_kind(os.path.join(project_dir, c["clip_id"])) == asset_kind]


@project_locked
def load_clip_asset(project_name: str, clip_id: str) -> Tuple[torch.Tensor, Optional[torch.Tensor], torch.Tensor, torch.Tensor, Dict[str, Any]]:
    """Loads a clip asset completely from disk.
    
    Returns:
        (video_tensor, audio_tensor, tail_frame_tensor, first_frame_tensor, meta_dict)
    """
    project_dir = get_project_dir(project_name)
    clip_dir = os.path.join(project_dir, clip_id)
    if not os.path.isdir(clip_dir):
        raise FileNotFoundError(f"[Clip Bin] Asset directory not found: '{clip_dir}'")

    require_clip_kind(clip_dir, "single")
    latent_file = os.path.join(clip_dir, "latent.safetensors")
    if st_load is not None:
        tensors = st_load(latent_file, device="cpu")
    else:
        try:
            tensors = torch.load(latent_file, map_location="cpu")
        except RuntimeError as exc:
            if "safetensors is not installed" in str(exc):
                with open(latent_file, "rb") as f:
                    tensors = torch.load(f, map_location="cpu")
            else:
                raise


    if "video" not in tensors:
        raise ValueError(f"[Clip Bin] '{latent_file}' does not contain 'video' tensor.")

    video = tensors["video"]
    audio = tensors.get("audio", None)

    # Load images
    first_path = os.path.join(clip_dir, "first_frame.png")
    tail_path = os.path.join(clip_dir, "tail_frame.png")

    if os.path.isfile(tail_path):
        tail_pil = Image.open(tail_path)
    else:
        tail_pil = create_placeholder_card("Tail Frame", clip_id)
    tail_tensor = pil_to_tensor(tail_pil)

    if os.path.isfile(first_path):
        first_pil = Image.open(first_path)
    else:
        first_pil = create_placeholder_card("First Frame", clip_id)
    first_tensor = pil_to_tensor(first_pil)

    # Load meta
    meta_json_path = os.path.join(clip_dir, "meta.json")
    meta_dict = {}
    if os.path.isfile(meta_json_path):
        try:
            with open(meta_json_path, "r", encoding="utf-8") as f:
                meta_dict = json.load(f)
        except Exception:
            pass

    return video, audio, tail_tensor, first_tensor, meta_dict


