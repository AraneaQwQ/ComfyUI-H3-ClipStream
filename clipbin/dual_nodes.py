"""Dual-variant Clip Bin nodes: Picker and Saver for 一采/二采 workflows.

These are NEW nodes that coexist with the existing MiniMaxClipBinPicker/Saver.
They manage clips containing two latent variants (一采 + 二采) in a single folder.

Usage:
  - DualSaver: receives latent from both 一采 and 二采 paths, saves to one card.
  - DualPicker: selects one card, outputs both latents for continuation.
"""

# Modified by RAFOLIE on 2026-09-28: native ComfyUI V3 schema and execution.
from comfy_api.latest import io

import os
import json
import logging
from typing import Any, Dict, List, Optional

import torch

from ._shared import _unpack_latent, pack_av_latent, _standardize_image_tensor, _standardize_audio_dict
from .dual_manager import (
    save_dual_clip_asset,
    load_dual_clip_asset,
    create_dual_placeholder_card,
    list_projects,
    VARIANTS,
)
from .clip_bin_manager import (
    load_project_index,
    filter_clips_by_kind,
    clip_asset_kind,
    clip_folder_fingerprint,
    pil_to_tensor,
    create_placeholder_card,
)

logger = logging.getLogger("minimax_clip_bin_dual")


def _latent_storage_key(latent: Optional[Dict[str, Any]]):
    """Returns the identities of the sample tensors backing a latent dict.

    Used to recognise when a bypassed 二采 branch passes the 一采 latent straight
    through into DualSaver's ``latent_二采`` input (same source link -> same
    tensors). Returns None if the latent shape is not recognised.
    """
    if not isinstance(latent, dict):
        return None
    samples = latent.get("samples")
    if samples is None:
        return None
    if isinstance(samples, torch.Tensor):
        tensors = (samples,)
    elif hasattr(samples, "tensors"):
        tensors = getattr(samples, "tensors")
    elif isinstance(samples, (tuple, list)):
        tensors = samples
    elif hasattr(samples, "unbind"):
        try:
            tensors = samples.unbind()
        except Exception:
            return None
    else:
        return None
    key = []
    for t in tensors:
        if not isinstance(t, torch.Tensor):
            return None
        key.append((t.data_ptr(), tuple(t.shape), tuple(t.stride()), str(t.dtype), str(t.device)))
    return tuple(key)


def _find_dual_clips(proj: str, log: bool = True) -> List[Dict[str, Any]]:
    """Returns dual clip dicts for a project. Tries the index first, falls back to disk scan."""
    try:
        idx = load_project_index(proj)
        clips = filter_clips_by_kind(proj, idx.get("clips", []), "dual")
        if clips:
            if log:
                logger.info("[Dual Picker] Found %d clip(s) in index for '%s'", len(clips), proj)
            return clips
    except Exception as e:
        if log:
            logger.warning("[Dual Picker] Index load failed for '%s': %s", proj, e)

    # Fallback: scan project directory for clip folders with latent files
    from .clip_bin_manager import get_project_dir
    try:
        proj_dir = get_project_dir(proj)
        scanned = []
        if os.path.isdir(proj_dir):
            for entry in sorted(os.listdir(proj_dir), reverse=True):
                entry_path = os.path.join(proj_dir, entry)
                if not os.path.isdir(entry_path) or entry.startswith("."):
                    continue
                # Check if this is a valid dual clip folder (has at least one variant latent)
                if clip_asset_kind(entry_path) == "dual":
                    meta_path = os.path.join(entry_path, "meta.json")
                    meta = {"clip_id": entry, "shot_tag": entry}
                    if os.path.isfile(meta_path):
                        try:
                            with open(meta_path, "r", encoding="utf-8") as f:
                                meta = json.load(f)
                        except Exception:
                            pass
                    scanned.append(meta)
        if scanned and log:
            logger.info("[Dual Picker] Found %d clip(s) via disk scan for '%s'", len(scanned), proj)
        return scanned
    except Exception as e:
        if log:
            logger.warning("[Dual Picker] Disk scan failed for '%s': %s", proj, e)
        return []








class MiniMaxClipBinDualSaverNode(io.ComfyNode):
    """Saves dual-variant (一采 + 二采) latents into a single Clip Bin card.

    At least one variant must be provided. If only 一采 is connected,
    the card will be marked as '仅一采'. If both are connected, it shows
    '含一采+二采'.
    """

    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id='MiniMaxClipBinDualSaver',
            display_name='MiniMax H3 Dual Clip Saver (一采+二采)',
            category='MiniMaxH3/ClipStream',
            is_output_node=True,
            inputs=[
                io.Latent.Input('latent_一采', tooltip='【一采 Latent】1次采样器输出的联合音画 Latent。首段可为空 (None)'),
                io.Latent.Input('latent_二采', optional=True, tooltip='【二采 Latent】2次采样器 (upscale) 输出的联合音画 Latent。未跑二采时可不接'),
                io.Image.Input('images_一采', optional=True, tooltip='【一采画面】一采路径解码后的帧序列 (来自 VAEDecode/Trim)'),
                io.Image.Input('images_二采', optional=True, tooltip='【二采画面】二采路径解码后的帧序列 (来自 VAEDecode/Trim)'),
                io.Audio.Input('audio_一采', optional=True, tooltip='【一采音频】一采路径的音频流'),
                io.Audio.Input('audio_二采', optional=True, tooltip='【二采音频】二采路径的音频流'),
                io.String.Input('project_name', optional=True, default='Default_Project', tooltip='【项目库名称】指定归档到哪个项目池'),
                io.String.Input('shot_tag', optional=True, default='Auto (自动编号)', tooltip="【镜头标签】如 'Shot 1'、'男主回眸'。填 Auto 则自动递增"),
                io.String.Input('prompt', optional=True, default='', tooltip='【本段提示词】正向提示词，存入 meta 供回顾'),
                io.String.Input('parent_clip_id', optional=True, default='', tooltip='【父镜头ID】连接 DualPicker 输出的 clip_id，记录血缘'),
                io.AnyType.Input('video_file_一采', optional=True, tooltip='【一采视频文件】VHS_VideoCombine 的 Filenames 输出或手动路径'),
                io.AnyType.Input('video_file_二采', optional=True, tooltip='【二采视频文件】VHS_VideoCombine 的 Filenames 输出或手动路径'),
                io.Boolean.Input('save_video', optional=True, default=True, tooltip='【归档视频】是否将完整 MP4 存入卡片文件夹'),
            ],
            outputs=[
                io.String.Output(display_name='clip_id'),
                io.Image.Output(display_name='preview_image'),
                io.String.Output(display_name='project_name'),
            ],
        )


    @classmethod
    def execute(
        cls,
        latent_一采: Dict[str, Any],
        latent_二采: Optional[Dict[str, Any]] = None,
        images_一采: Optional[torch.Tensor] = None,
        images_二采: Optional[torch.Tensor] = None,
        audio_一采: Optional[Dict[str, Any]] = None,
        audio_二采: Optional[Dict[str, Any]] = None,
        project_name: str = "Default_Project",
        shot_tag: str = "Auto (自动编号)",
        prompt: str = "",
        parent_clip_id: str = "",
        video_file_一采: Any = "",
        video_file_二采: Any = "",
        save_video: bool = True,
        **kwargs
    ) -> io.NodeOutput:
        # When the 二采 group is bypassed, ComfyUI's bypass pass-through can route
        # the 一采 latent to latent_二采 as well (the prompt literally contains the
        # same source link for both inputs). Saving that would create a fake 二采
        # variant in the card, and the Picker would show 二采·原始/裁切后 even though
        # 二采 never ran. Treat a shared source as "二采 not provided".
        if latent_一采 is not None and latent_二采 is not None:
            key_a = _latent_storage_key(latent_一采)
            key_b = _latent_storage_key(latent_二采)
            if key_a is not None and key_a == key_b:
                logger.info("[Dual Saver] latent_二采 shares its source with latent_一采 (二采 bypassed?); saving 一采 only.")
                latent_二采 = None
                images_二采 = None
                audio_二采 = None
                video_file_二采 = ""

        meta_obj, clip_dir, preview_pil = save_dual_clip_asset(
            latent_a=latent_一采,
            latent_b=latent_二采,
            images_a=images_一采,
            images_b=images_二采,
            audio_a=audio_一采,
            audio_b=audio_二采,
            project_name=project_name,
            shot_tag=shot_tag,
            prompt=prompt,
            parent_clip_id=parent_clip_id,
            video_file_name_a=video_file_一采,
            video_file_name_b=video_file_二采,
            save_video=save_video,
        )

        preview_tensor = pil_to_tensor(preview_pil)

        try:
            import folder_paths
            base_dir = folder_paths.get_output_directory()
            subfolder = os.path.relpath(clip_dir, base_dir)
        except Exception:
            subfolder = ""

        ui_images = [{
            "filename": "preview.png",
            "subfolder": subfolder,
            "type": "output"
        }]

        variant_str = " + ".join(meta_obj.variant_labels)
        logger.info("[Dual Saver] Stored '%s' (%s) in '%s'", meta_obj.clip_id, variant_str, project_name)

        return io.NodeOutput(meta_obj.clip_id, preview_tensor, project_name, ui={'images': ui_images})


class MiniMaxClipBinDualPickerNode(io.ComfyNode):
    """Selects a dual-variant clip card and outputs both 一采 and 二采 latents.

    Modes:
      - Auto: empty bin → outputs empty latents (首段); non-empty → loads latest
      - Force Initial: always outputs empty latents (no continuation)
      - Strict Chaining: requires a clip, errors if bin is empty

    If the selected card only has 一采, the 二采 output will be empty (None).

    The last output, ``continued``, is True when this run actually loaded a
    continuation card and False when it fell back to initial generation.
    """

    @classmethod
    def define_schema(cls) -> io.Schema:
        projects = list_projects()
        default_proj = projects[0] if projects else 'Default_Project'
        return io.Schema(
            node_id='MiniMaxClipBinDualPicker',
            display_name='MiniMax H3 Dual Clip Picker (一采+二采)',
            category='MiniMaxH3/ClipStream',
            inputs=[
                io.String.Input('project_name', default=default_proj, tooltip='【项目库】仅读取 Dual Clip Saver 保存的卡片；普通 Saver 卡片不作为接续源'),
                io.Combo.Input('mode', options=['Auto (首段全新 / 后续自动接续)', 'Force Initial (强制首段，无上下文)', 'Strict Chaining (严格接续，空库报错)'], default='Auto (首段全新 / 后续自动接续)', tooltip='【运行模式】\n• Auto：空库自动首段；非空自动接续最新\n• Force Initial：强制首段\n• Strict：空库报错'),
                io.String.Input('clip_selection', default='latest', tooltip="【镜头定位】'latest' = 自动最新；或填 clip_id / shot 名称精确匹配"),
            ],
            outputs=[
                io.Latent.Output(display_name='latent_一采'),
                io.Latent.Output(display_name='latent_二采'),
                io.Image.Output(display_name='first_frame'),
                io.Image.Output(display_name='tail_frame'),
                io.String.Output(display_name='clip_id'),
                io.String.Output(display_name='project_name'),
                io.String.Output(display_name='prompt'),
                io.Boolean.Output(display_name='continued'),
            ],
        )


    @classmethod
    def fingerprint_inputs(cls, project_name: str = "Default_Project",
                           mode: str = "Auto (首段全新 / 后续自动接续)",
                           clip_selection: str = "latest", **kwargs):
        # This node reads mutable disk state, but its output only depends on the
        # clip it resolves to and that clip's files.  Key the cache on those so an
        # unchanged selection can be reused, while a newly saved card (Auto +
        # latest) or an overwritten card still changes the key.  Anything that
        # cannot be resolved returns NaN (never equal), keeping the old
        # always-rerun fallback for errors.
        try:
            p_name = (project_name or "Default_Project").strip()
            if mode.startswith("Force Initial"):
                return ("initial", p_name, mode)
            sel = (clip_selection or "latest").strip()
            auto_latest = sel.lower() in ("latest", "", "0", "auto", "default")
            clips = _find_dual_clips(p_name, log=False)
            if mode.startswith("Auto") and not clips and auto_latest:
                return ("initial", p_name, mode)
            if not clips:
                return float("NaN")
            if auto_latest:
                target_clip_id = clips[0]["clip_id"]
            else:
                matched = [c for c in clips if sel in c.get("clip_id", "") or sel in c.get("shot_tag", "")]
                if not matched:
                    return float("NaN")
                target_clip_id = matched[0]["clip_id"]
            token = clip_folder_fingerprint(p_name, target_clip_id)
            if token is None:
                return float("NaN")
            return ("clip", p_name, mode, target_clip_id, token)
        except Exception:
            return float("NaN")

    @classmethod
    def execute(
        cls,
        project_name: str = "Default_Project",
        mode: str = "Auto (首段全新 / 后续自动接续)",
        clip_selection: str = "latest",
        **kwargs
    ) -> io.NodeOutput:
        p_name = (project_name or "Default_Project").strip()

        # --- Initial / Force Initial mode ---
        is_initial = mode.startswith("Force Initial")
        auto_latest = (clip_selection or "latest").strip().lower() in ("latest", "", "0", "auto", "default")
        if not is_initial and mode.startswith("Auto") and auto_latest:
            clips_check = _find_dual_clips(p_name)
            if len(clips_check) == 0:
                is_initial = True

        if is_initial:
            logger.info("[Dual Picker] Initial generation for '%s' (no context).", p_name)
            card = create_placeholder_card("✨ 首段模式", f"Project: {p_name} | 无接续源，全新生成")
            placeholder = pil_to_tensor(card)
            return io.NodeOutput(None, None, placeholder, placeholder, '[INITIAL]', p_name, '', False, ui={'images': []})

        # --- Strict mode with empty bin ---
        if mode.startswith("Strict"):
            if not _find_dual_clips(p_name):
                raise ValueError(f"DualPicker: 项目 '{p_name}' 无卡片。请用 Auto 模式生成首段。")

        # --- Resolve target clip ---
        clips = _find_dual_clips(p_name)
        if not clips:
            raise ValueError(f"DualPicker: 项目 '{p_name}' 无卡片。")

        sel = (clip_selection or "latest").strip()
        if sel.lower() in ("latest", "", "0", "auto", "default"):
            target_clip_id = clips[0]["clip_id"]
        else:
            matched = [c for c in clips if sel in c.get("clip_id", "") or sel in c.get("shot_tag", "")]
            if not matched:
                raise ValueError("Dual Picker 在当前项目中找不到匹配卡片，请从卡片列表选择。")
            target_clip_id = matched[0]["clip_id"]
        logger.info("[Dual Picker] Resolved target: '%s' (from %d clips, sel='%s')", target_clip_id, len(clips), sel)

        # --- Load dual asset ---
        data = load_dual_clip_asset(p_name, target_clip_id)
        meta = data["meta"]
        variants = data["variants"]

        # Extract latents
        latent_a = variants.get("一采", {}).get("latent")
        latent_b = variants.get("二采", {}).get("latent")

        # Use first available variant's frames for display
        first_frame = None
        tail_frame = None
        for vname in ("一采", "二采"):
            v = variants.get(vname, {})
            if v.get("first_frame") is not None:
                first_frame = v["first_frame"]
                tail_frame = v.get("tail_frame")
                break

        if first_frame is None:
            card = create_placeholder_card(meta.get("shot_tag", "?"), f"{target_clip_id}")
            first_frame = pil_to_tensor(card)
            tail_frame = first_frame

        prompt_str = meta.get("prompt", "")
        variant_str = "+".join([v for v in ("一采", "二采") if variants.get(v, {}).get("has_latent", False)])
        logger.info("[Dual Picker] Loaded '%s' (%s) from '%s'", target_clip_id, variant_str, p_name)

        return io.NodeOutput(latent_a, latent_b, first_frame, tail_frame, target_clip_id, p_name, prompt_str, True, ui={'images': []})


NODE_LIST = [MiniMaxClipBinDualSaverNode, MiniMaxClipBinDualPickerNode]
