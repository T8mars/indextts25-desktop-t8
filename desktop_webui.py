"""IndexTTS 2.5-only desktop WebUI for the T8star-Aix Electron package."""

from __future__ import annotations

import argparse
import gc
import html as html_lib
import json
import os
import secrets
import shutil
import threading
import time
import traceback
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import gradio as gr
import torch
import uvicorn

from audio_quality import analyze_reference_audio, prepare_reference_audio, waveform_html
from candidate_quality import combined_candidate_score, select_best_candidate, technical_audio_review
from desktop_candidate_workspace import CandidateWorkspace
from context_emotion import suggest_context_emotions
from audiocpp_backend import (
    AUDIOCPP_MODEL_REPOSITORY,
    probe_audiocpp,
    run_audiocpp,
)
from audiocpp_component_manager import (
    component_status as audiocpp_component_status,
    install_model as install_audiocpp_model,
    install_runtime as install_audiocpp_runtime,
)
from desktop_project_bundle import export_project, import_project
from desktop_job_queue import DesktopJobQueue
from desktop_voice_library import VoiceLibrary, VoiceProfile, safe_voice_file_stem
from desktop_presets import delete_preset, list_presets, load_preset, save_preset
from desktop_tasks import (
    create_task,
    load_task,
    set_task_status,
    task_choices,
    update_task_line,
)
from desktop_generation_controls import (
    allocate_native_chunk_durations,
    apply_duration_policy,
    build_desktop_plan,
    concatenate_with_pauses,
    ensure_terminal_punctuation,
    normalize_preflight_text,
    postprocess_waveform,
    preflight_plan_rows,
    run_with_long_text_guard,
    separate_repeated_characters,
)
from desktop_model_lifecycle import DesktopModelLifecycle
from desktop_api import (
    DesktopTTSService,
    InferenceCoordinator,
    ShutdownController,
    create_api_app,
)
from desktop_streaming_audio import BundledStreamingAudio
from confucius_asr import close_all_managers, set_gpu_coordinator
from confucius_asr_gateway import ConfuciusDesktopGateway, build_confucius_router
from dialogue_runtime import (
    DialogueLine,
    compose_timeline,
    fit_duration_factor,
    missing_roles,
    parse_batch_script,
    parse_srt,
)
from speech_review import ASR_BACKENDS, ASR_MODELS, asr_available, review_transcript, transcribe_audio_file
from timeline_tools import (
    TIMELINE_DOCUMENT_MAX_BYTES,
    TIMELINE_HEADERS,
    apply_timeline_drag_payload,
    apply_timeline_edits,
    editable_timeline_document,
    editable_timeline_script,
    move_timeline_row,
    parse_editable_timeline_document,
    render_timeline_html,
    rewrite_srt,
    timeline_rows,
)
from indextts.infer_v2_5 import IndexTTS2
from indextts.speech_rate_guard import (
    assess_segment_speech_rates,
    retry_candidate_improves_rate,
)
from indextts.utils.reference_condition_cache import ReferenceConditionCache
from indextts.utils.audio_io import load_audio_file, save_audio_file
from generation_cancellation import generation_cancellation
from indextts.utils.front import probe_text_normalization
from indextts.pronunciation import (
    ANNOTATION_PATTERN,
    PronunciationEntry,
    PronunciationValidationError,
    entries_from_rows,
    entries_to_rows,
    format_pronunciation_report,
    load_dictionary,
    make_annotation,
    process_pronunciation_text,
    save_dictionary,
    validate_reading,
)
from runtime_acceleration import (
    MODES,
    describe_acceleration_failure,
    format_acceleration_report,
    format_acceleration_summary,
    probe_acceleration,
    resolve_acceleration,
)
from runtime_metrics import (
    finish_runtime_measurement,
    format_runtime_metrics,
    start_runtime_measurement,
)
from segment_rate_workspace import (
    SEGMENT_RATE_HEADERS,
    compose_segment_workspace,
    load_segment_workspace,
    render_segment_rate_html,
    segment_choices,
    segment_rate_rows,
    select_replacement_audio,
    selected_segment_artifacts,
    write_segment_workspace,
)


APP_TITLE = "T8star-Aix · IndexTTS 2.5"
DESKTOP_VERSION = "0.26.7"
MODEL_MANIFEST = json.loads(
    (Path(__file__).resolve().parent / "desktop_model_manifest.json").read_text(encoding="utf-8")
)
OFFICIAL_MODEL_REVISION = MODEL_MANIFEST["modelRevision"]
OFFICIAL_MODEL_SIZES = {
    relative_path: metadata["size"]
    for relative_path, metadata in MODEL_MANIFEST["files"].items()
}
EMOTION_MODES = ["跟随音色参考", "情感参考音频", "八维情感向量", "情感描述文本"]
EMOTION_LABELS = ["喜", "怒", "哀", "惧", "厌恶", "低落", "惊喜", "平静"]
PROFILE_EMOTION_MODE_IDS = ("speaker", "reference_audio", "vector", "text")
HISTORY_LOCK = threading.Lock()
HISTORY_RAW_CACHE: dict[str, tuple[tuple[int, int], list[str]]] = {}
DICTIONARY_FILENAME = "pronunciation_dictionary.yaml"
DICTIONARY_HEADERS = ["文字/词语", "语言", "读音", "启用", "区分大小写"]
LANGUAGE_CHOICES = [
    ("中文（ZH）", "ZH"),
    ("英语（EN）", "EN"),
    ("日语（JA）", "JA"),
    ("西班牙语（ES）", "ES"),
    ("阿拉伯语（AR）", "AR"),
]
DICTIONARY_LANGUAGES = [value for _label, value in LANGUAGE_CHOICES]


def normalize_emotion_mode_index(value, available_count: int | None = None) -> int:
    """Normalize current and legacy emotion-mode values to a safe UI index."""

    count = len(EMOTION_MODES) if available_count is None else max(1, int(available_count))
    count = min(count, len(EMOTION_MODES))
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned in EMOTION_MODES:
            index = EMOTION_MODES.index(cleaned)
        elif cleaned in PROFILE_EMOTION_MODE_IDS:
            index = PROFILE_EMOTION_MODE_IDS.index(cleaned)
        else:
            try:
                index = int(cleaned)
            except ValueError:
                index = 0
    else:
        try:
            index = int(value)
        except (TypeError, ValueError):
            index = 0
    return index if 0 <= index < count else 0


def emotion_mode_ui_value(value, available_count: int | None = None) -> str:
    """Return the choice label required when a Radio is used as an event output."""

    return EMOTION_MODES[normalize_emotion_mode_index(value, available_count)]
LOW_VRAM_THRESHOLD_GB = 10.0
SAMPLE_PRONUNCIATION_ENTRIES = [
    PronunciationEntry("要求", "YAO4 QIU2", "ZH"),
    PronunciationEntry("银行", "YIN2 HANG2", "ZH"),
    PronunciationEntry("行长", "HANG2 ZHANG3", "ZH"),
    PronunciationEntry("重庆", "CHONG2 QING4", "ZH"),
    PronunciationEntry(
        "Bilibili", "B IY1 . L IY1 . B IY1 . L IY1", "EN", True, False
    ),
    PronunciationEntry("上手", "じょうず", "JA"),
]
SAMPLE_PRONUNCIATION_TEXT = (
    "小明<要求|YAO4 QIU2>这个题的答案是多少。今天的<行程|XING2 CHENG2>顺利，"
    "<银行|YIN2 HANG2>的<行长|HANG2 ZHANG3>去了<重庆|CHONG2 QING4>。"
)
SAMPLE_BATCH_SCRIPT = (
    "旁白|欢迎使用逐句情感控制。|ZH|1.0|text:平静、从容地介绍\n"
    "旁白|等等，这件事太令人震惊了！|ZH|1.0|vector:0,0,0,0,0,0,0.8,0\n"
    "旁白|现在恢复角色音色库里的默认情感。|ZH|1.0\n"
    "旁白|This is a real English example.|EN|1.0|text:平静、自然"
)
SAMPLE_SRT_SCRIPT = """1
00:00:00,000 --> 00:00:03,000
[旁白|emotion=text:平静、从容地介绍] 欢迎使用 IndexTTS 2.5。

2
00:00:03,200 --> 00:00:06,000
[旁白|emotion=vector:0,0.8,0,0,0,0,0,0] 这一次，同一个角色变得生气。"""


def format_text_normalization_notice(status: dict) -> str:
    """Build the number/year help shown beside the generation control."""
    package = status.get("package") or "wetext/WeTextProcessing"
    version = status.get("version") or "未安装"
    if status.get("verified"):
        headline = (
            f"✅ **中文数字/日期归一化已就绪：** 整合包内置 `{package} {version}`，"
            "已验证 `1939年` → `一九三九年`。"
        )
    else:
        detail = str(status.get("error") or "自检未通过").replace("`", "'")
        headline = (
            f"⚠️ **中文数字/日期归一化当前不可用：** `{package} {version}`；{detail}。"
            "生成前请把数字直接写成希望朗读的中文。"
        )
    return (
        headline
        + " 年份通常按位读，例如 `1939年` 读作“一九三九年”；"
        "数量则按数值读，例如 `1939个人` 读作“一千九百三十九个人”。"
        "取消“文本归一化”时，文本会原样交给模型，阿拉伯数字的读法可能不稳定。"
    )


def describe_dialogue_timing_settings(
    script_type: str,
    timeline_policy: str,
    fit_slots: bool,
    slot_mode: str,
    tolerance_ms: int,
    batch_gap_ms: int,
) -> str:
    """Explain the effective timing behavior in user-facing language."""

    script_type = str(script_type or "batch")
    timeline_policy = str(timeline_policy or "shift")
    slot_mode = str(slot_mode or "pad")
    tolerance_ms = max(0, int(tolerance_ms or 0))
    batch_gap_ms = max(0, int(batch_gap_ms or 0))

    if script_type == "batch":
        conflict = (
            "当前选择了“保留起点并混音”。普通批量台词没有 SRT 起点，"
            "多句可能从 0 秒同时播放；请改成“顺延，避免重叠”。"
            if timeline_policy == "overlay"
            else f"台词按顺序排列，每句结束后保留 {batch_gap_ms} 毫秒静音。"
        )
        warning = "\n\n> **注意：当前配置会导致普通批量台词重叠。**" if timeline_policy == "overlay" else ""
        return (
            "### 当前设置解释：普通批量台词\n\n"
            f"- {conflict}\n"
            "- “适配 SRT 字幕槽位”、收尾模式和允许误差在批量模式下不生效。\n"
            f"- 推荐：**顺延，避免重叠 + 句间静音 {batch_gap_ms or 200} 毫秒**。"
            f"{warning}"
        )

    conflict = (
        "保留每条 SRT 的原始开始时间；前一句超时会与下一句重叠混音。"
        if timeline_policy == "overlay"
        else "前一句超时会把后一句顺延，保证两句不重叠，但成品可能比原 SRT 更长。"
    )
    if not fit_slots:
        slot_description = (
            "未启用时长适配：模型按自然长度生成；下方收尾模式和允许误差不会生效。"
        )
    else:
        mode_descriptions = {
            "native": (
                "原生单次适配：把 SRT 目标时长直接交给 IndexTTS 2.5，"
                "最后补齐或裁到槽位长度；允许误差不参与该模式。"
            ),
            "natural": (
                f"自然适配：与槽位相差超过 {tolerance_ms} 毫秒时调整语速再生成一次，"
                "不补静音、不裁剪，优先保证台词完整。"
            ),
            "pad": (
                f"不丢字模式：与槽位相差超过 {tolerance_ms} 毫秒时先调整语速；"
                "不足补静音，超长完整保留。"
            ),
            "exact": (
                f"强制精确：与槽位相差超过 {tolerance_ms} 毫秒时先调整语速；"
                "不足补静音，超长直接裁剪，槽位太短时可能丢失句尾。"
            ),
        }
        slot_description = mode_descriptions.get(slot_mode, mode_descriptions["pad"])
    return (
        "### 当前设置解释：SRT 字幕配音\n\n"
        f"- **时间冲突：** {conflict}\n"
        f"- **时长处理：** {slot_description}\n"
        "- “普通批量句间静音”对 SRT 不生效；SRT 的停顿来自时间码。"
    )


def profile_emotion_kwargs(
    tts: IndexTTS2,
    profile: VoiceProfile,
    qwen_emotion_available: bool,
) -> dict:
    """Resolve one saved role's emotion without leaking it to another role."""

    mode = profile.emotion_mode
    result = {
        "emo_audio_prompt": None,
        "emo_alpha": float(profile.emotion_strength),
        "emo_vector": None,
        "use_emo_text": False,
        "emo_text": None,
        "use_random": False,
    }
    if mode == "speaker":
        return result
    if mode == "reference_audio":
        emotion_audio = Path(profile.emotion_audio_path)
        if not emotion_audio.is_file():
            raise ValueError(f"角色“{profile.name}”的情感参考音频不存在：{emotion_audio}")
        result["emo_audio_prompt"] = str(emotion_audio)
        return result
    if mode == "vector":
        result["emo_vector"] = tts.normalize_emo_vec(
            list(profile.emotion_vector), apply_bias=True
        )
        result["use_random"] = bool(profile.emotion_use_random)
        return result
    if mode == "text":
        if not qwen_emotion_available:
            raise ValueError(
                f"角色“{profile.name}”使用文本情感，但当前低显存模式未加载 QwenEmotion。"
            )
        result["use_emo_text"] = True
        result["emo_text"] = profile.emotion_text.strip() or None
        return result
    raise ValueError(f"角色“{profile.name}”使用了未知情感模式：{mode}")


def line_emotion_kwargs(
    tts: IndexTTS2,
    profile: VoiceProfile,
    line: DialogueLine,
    qwen_emotion_available: bool,
) -> tuple[dict, str]:
    """Apply a line override without changing the saved role default."""

    mode = str(line.emotion_mode or "inherit")
    if mode == "inherit":
        return profile_emotion_kwargs(tts, profile, qwen_emotion_available), "role_default"
    result = {
        "emo_audio_prompt": None,
        "emo_alpha": float(line.emotion_strength),
        "emo_vector": None,
        "use_emo_text": False,
        "emo_text": None,
        "use_random": False,
    }
    if mode == "speaker":
        return result, "line_override"
    if mode == "vector":
        if line.emotion_vector is None or len(line.emotion_vector) != 8:
            raise ValueError(f"第 {line.index} 条台词的八维情感向量无效。")
        result["emo_vector"] = tts.normalize_emo_vec(
            list(line.emotion_vector), apply_bias=True
        )
        result["use_random"] = bool(line.emotion_use_random)
        return result, "line_override"
    if mode == "text":
        if not qwen_emotion_available:
            raise ValueError(
                f"第 {line.index} 条台词使用文本情感，但当前低显存模式未加载 QwenEmotion。"
            )
        result["use_emo_text"] = True
        result["emo_text"] = line.emotion_text.strip() or line.text
        return result, "line_override"
    raise ValueError(f"第 {line.index} 条台词使用了未知情感模式：{mode}")

CSS = """
.gradio-container {
  width: min(100%, 1480px) !important;
  max-width: 1480px !important;
  margin: 0 auto !important;
}
.gradio-container main.fillable {
  width: 100% !important;
  max-width: none !important;
  padding: clamp(18px, 2.2vw, 34px) !important;
  padding-bottom: 112px !important;
}
.gradio-container main.fillable > .wrap,
.gradio-container main.fillable .contain,
.gradio-container #component-0 {
  width: 100% !important;
  max-width: none !important;
}
.t8-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 32px;
  padding: clamp(18px, 2vw, 26px) clamp(20px, 2.2vw, 30px);
  margin-bottom: 14px;
  border: 1px solid rgba(251, 114, 153, .28);
  border-radius: 18px;
  background: linear-gradient(135deg, rgba(251,114,153,.13), rgba(89,125,255,.08));
}
.t8-header-title { min-width: 0; }
.t8-eyebrow { color: #fb7299; font-size: 11px; font-weight: 750; letter-spacing: .11em; }
.t8-header-copy { flex: 0 0 auto; text-align: right; }
.t8-header h1 { margin: 7px 0 0 !important; font-size: clamp(27px, 2.6vw, 38px) !important; line-height: 1.08 !important; }
.t8-header p { margin: 3px 0 !important; opacity: .8; }
.t8-credit { color: #fb7299; font-weight: 700; }
.t8-primary-grid {
  display: grid !important;
  grid-template-columns: minmax(320px, .78fr) minmax(0, 1.5fr);
  align-items: stretch !important;
  gap: 16px !important;
}
.t8-prompt-audio { align-self: stretch !important; }
.t8-prompt-audio > div { height: 100% !important; }
.t8-meta-row { align-items: end !important; }
.t8-section { border-radius: 14px !important; }
.t8-pronunciation-tip {
  align-items: center !important;
  gap: 18px !important;
  margin: 14px 0 8px !important;
  padding: 14px 16px !important;
  border: 1px solid rgba(251, 114, 153, .38) !important;
  border-radius: 14px !important;
  background: linear-gradient(120deg, rgba(251,114,153,.11), rgba(255,255,255,.72)) !important;
}
.t8-pronunciation-tip .prose { margin: 0 !important; }
.t8-pronunciation-tip p { margin: 2px 0 !important; }
.t8-pronunciation-tip code { color: #c52f68; font-weight: 700; }
.t8-pronunciation-accordion {
  border: 1px solid rgba(251, 114, 153, .3) !important;
  box-shadow: 0 8px 24px rgba(31, 41, 55, .045) !important;
}
.t8-pronunciation-accordion > button { font-weight: 750 !important; color: #d63372 !important; }
.t8-timing-summary {
  margin: 10px 0 6px !important;
  padding: 14px 16px !important;
  border: 1px solid rgba(89,125,255,.26) !important;
  border-radius: 14px !important;
  background: linear-gradient(120deg, rgba(89,125,255,.08), rgba(251,114,153,.08)) !important;
}
.t8-timing-summary .prose { margin: 0 !important; }
.t8-timing-summary h3 { margin: 0 0 7px !important; font-size: 16px !important; }
.t8-timing-summary p,.t8-timing-summary li { font-size: 13px !important; line-height: 1.55 !important; }
.t8-timing-guide { border: 1px solid rgba(89,125,255,.22) !important; }
.t8-timing-guide > button { font-weight: 750 !important; color: #3156c8 !important; }
.t8-actions { gap: 14px !important; }
.t8-generate { min-height: 48px; }
.t8-desktop-toolbar {
  align-items: center !important;
  gap: 10px !important;
  margin: 10px 0 14px !important;
  padding: 10px !important;
  border: 1px solid rgba(89,125,255,.18);
  border-radius: 12px;
  background: rgba(89,125,255,.045);
}
.t8-desktop-toolbar button { min-height: 38px; }
.t8-storage-paths { margin: -4px 4px 12px !important; opacity: .72; font-size: 12px; }
.t8-action-dock {
  position: fixed !important;
  z-index: 1000 !important;
  left: 50% !important;
  bottom: max(12px, env(safe-area-inset-bottom)) !important;
  transform: translateX(-50%) !important;
  width: min(calc(100vw - 32px), 1420px) !important;
  align-items: center !important;
  gap: 12px !important;
  margin: 0 !important;
  padding: 12px 14px !important;
  border: 1px solid rgba(251,114,153,.42) !important;
  border-radius: 16px !important;
  background: color-mix(in srgb, var(--body-background-fill) 92%, transparent) !important;
  box-shadow: 0 14px 38px rgba(15,23,42,.24), 0 2px 9px rgba(251,114,153,.13) !important;
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
}
.t8-action-dock .prose {
  flex: 1 1 auto !important;
  min-width: 220px !important;
  margin: 0 !important;
}
.t8-action-dock .prose p { margin: 0 !important; line-height: 1.45 !important; }
.t8-action-dock button { min-height: 52px !important; font-weight: 760 !important; }
.t8-action-dock .t8-generate { min-width: 210px !important; }
.t8-action-dock .t8-download { min-width: 150px !important; }
.t8-action-dock .t8-stop { min-width: 132px !important; }
.t8-live-shell { display: grid; gap: 14px; }
.t8-live-card {
  border: 1px solid var(--border-color-primary); border-radius: 14px;
  padding: 18px; background: var(--block-background-fill);
}
.t8-live-controls { display: flex; gap: 10px; flex-wrap: wrap; align-items: end; }
.t8-live-field { display: grid; gap: 6px; min-width: 170px; flex: 1 1 190px; }
.t8-live-field label { font-size: 13px; font-weight: 700; }
.t8-live-help { display: block; font-size: 12px; line-height: 1.45; opacity: .72; }
.t8-live-field select, .t8-live-field input, .t8-live-field textarea {
  box-sizing: border-box; width: 100%; border: 1px solid var(--border-color-primary);
  border-radius: 9px; padding: 10px; background: var(--input-background-fill);
  color: var(--body-text-color);
}
.t8-live-caption { min-height: 160px; white-space: pre-wrap; font-size: 20px; line-height: 1.7; }
.t8-live-preview { min-height: 32px; white-space: pre-wrap; opacity: .62; font-size: 17px; }
.t8-live-status { font-weight: 700; }
.t8-live-status[data-tone="recording"] { color: #ef2b82; }
.t8-live-status[data-tone="error"] { color: #e34b4b; }
.t8-live-status[data-tone="ready"] { color: #1f9d68; }
.t8-live-actions { align-items: stretch !important; }
.t8-live-actions button {
  box-sizing: border-box; height: 44px; min-height: 44px; margin: 0;
  padding: 0 20px; display: inline-flex; align-items: center;
  justify-content: center; line-height: 1; font-weight: 750;
}
.t8-live-primary { background: #ef2b82; color: white; border: 0; border-radius: 9px; }
.t8-live-secondary { border: 1px solid var(--border-color-primary); border-radius: 9px; }
.t8-dock-progress-host {
  flex: 1 1 420px !important;
  min-width: 280px !important;
}
.t8-dock-progress { display: grid; gap: 6px; width: 100%; }
.t8-dock-progress-copy { display: flex; justify-content: space-between; gap: 12px; font-size: 12px; }
.t8-dock-progress-copy strong { font-size: 13px; }
.t8-dock-progress-copy span { opacity: .72; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.t8-dock-progress progress { width: 100%; height: 10px; accent-color: #ff3d9b; }
.t8-reference-health { margin-top: 8px !important; }
.t8-reference-summary { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 9px 11px; border: 1px solid rgba(89,125,255,.2); border-radius: 11px; background: rgba(89,125,255,.045); font-size: 12px; }
.t8-reference-summary strong { font-size: 13px; }
.t8-reference-summary.good strong { color: #14804a; }
.t8-reference-summary.warn strong { color: #b45309; }
.t8-reference-summary.bad strong { color: #b91c1c; }
.t8-reference-summary span { opacity: .78; }
.t8-dialogue-preview { max-height: 430px !important; overflow: auto !important; }
.t8-recorder { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; padding: 3px 0; }
.t8-recorder button, .t8-recorder select { font: inherit; font-size: 13px; color: var(--body-text-color); border: 1px solid var(--border-color-primary); border-radius: 8px; padding: 6px 10px; background: var(--block-background-fill); cursor: pointer; }
.t8-recorder button:hover { border-color: var(--primary-500); }
.t8-recorder button[data-action="start"]::before { content: "●"; color: #e04968; padding-right: 5px; }
.t8-recorder select { max-width: 180px; }
.t8-recorder [hidden] { display: none !important; }
.t8-recorder output { font-size: 13px; font-variant-numeric: tabular-nums; }
.t8-timeline { padding: 14px; border: 1px solid rgba(251,114,153,.28); border-radius: 14px; background: rgba(255,255,255,.68); overflow: hidden; }
.t8-timeline-scale { display: flex; justify-content: space-between; font-size: 11px; opacity: .7; margin-bottom: 8px; }
.t8-timeline-track { position: relative; height: 38px; margin: 6px 0; border-radius: 8px; background: rgba(148,163,184,.13); overflow: hidden; touch-action: none; }
.t8-timeline-bar { position: absolute; top: 4px; bottom: 4px; min-width: 8px; padding: 5px 12px; border-radius: 6px; color: #152238; font-size: 11px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; cursor: grab; user-select: none; touch-action: none; box-shadow: 0 2px 8px rgba(15,23,42,.12); }
.t8-timeline-bar.t8-dragging { cursor: grabbing; z-index: 4; box-shadow: 0 5px 16px rgba(15,23,42,.28); }
.t8-timeline-bar-label { position: relative; z-index: 2; pointer-events: none; }
.t8-timeline-handle { position: absolute; z-index: 5; top: 0; bottom: 0; width: 9px; background: rgba(255,255,255,.42); cursor: ew-resize; }
.t8-timeline-handle:hover { background: rgba(255,255,255,.78); }
.t8-timeline-handle-start { left: 0; border-radius: 6px 0 0 6px; }
.t8-timeline-handle-end { right: 0; border-radius: 0 6px 6px 0; }
.t8-timeline-word { pointer-events: none; z-index: 3; }
#t8-timeline-drag-payload { display: none !important; }
.t8-timeline-hint,.t8-timeline-empty { margin-top: 9px; font-size: 12px; opacity: .68; }
.t8-rate-chart { display: grid; gap: 9px; padding: 12px; border: 1px solid rgba(89,125,255,.22); border-radius: 14px; background: rgba(255,255,255,.68); }
.t8-rate-legend,.t8-rate-empty { font-size: 12px; opacity: .72; }
.t8-rate-card { padding: 10px 12px; border-radius: 10px; background: rgba(148,163,184,.08); }
.t8-rate-title { display: flex; justify-content: space-between; gap: 10px; align-items: center; }
.t8-rate-badge { padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 750; }
.t8-rate-badge.stable { background: rgba(34,197,94,.16); color: #147a38; }
.t8-rate-badge.suspect { background: rgba(239,68,68,.16); color: #b91c1c; }
.t8-rate-badge.short { background: rgba(148,163,184,.2); color: #475569; }
.t8-rate-track { position: relative; height: 10px; margin: 8px 0 5px; overflow: hidden; border-radius: 999px; background: rgba(148,163,184,.18); }
.t8-rate-fill { display: block; height: 100%; border-radius: inherit; }
.t8-rate-fill.stable { background: linear-gradient(90deg,#34d399,#22c55e); }
.t8-rate-fill.suspect { background: linear-gradient(90deg,#fb7185,#ef4444); }
.t8-rate-fill.short { background: #94a3b8; }
.t8-rate-baseline { position: absolute; top: -2px; bottom: -2px; width: 2px; background: #3156c8; box-shadow: 0 0 0 1px rgba(255,255,255,.7); }
.t8-rate-meta,.t8-rate-text { font-size: 12px; line-height: 1.45; }
.t8-rate-meta { color: #475569; }
.t8-rate-text { margin-top: 3px; overflow-wrap: anywhere; }
.t8-history-toolbar { align-items: end !important; gap: 10px !important; }
.t8-history-count { margin: 2px 4px 10px !important; font-size: 12px; opacity: .72; }
.t8-history-layout { align-items: flex-start !important; gap: 16px !important; }
.t8-history-list,.t8-history-detail {
  padding: 14px !important;
  border: 1px solid rgba(148,163,184,.2) !important;
  border-radius: 16px !important;
  background: color-mix(in srgb, var(--block-background-fill) 94%, rgba(89,125,255,.06)) !important;
  box-shadow: 0 8px 26px rgba(15,23,42,.045) !important;
}
.t8-history-detail { position: sticky !important; top: 12px !important; }
.t8-history-detail-card {
  min-height: 110px;
  padding: 14px 16px !important;
  border: 1px solid rgba(251,114,153,.24) !important;
  border-radius: 13px !important;
  background: linear-gradient(125deg, rgba(251,114,153,.08), rgba(89,125,255,.055)) !important;
}
.t8-history-detail-card h3 { margin: 0 0 8px !important; font-size: 17px !important; }
.t8-history-detail-card p { margin: 4px 0 !important; font-size: 12px !important; line-height: 1.55 !important; }
.t8-history-table table { table-layout: fixed !important; }
.t8-history-table td,.t8-history-table th { padding: 10px 9px !important; }
.t8-history-table td { overflow: hidden !important; text-overflow: ellipsis !important; white-space: nowrap !important; }
.t8-history-table tbody tr { cursor: pointer; }
.t8-history-table tbody tr:hover { background: rgba(251,114,153,.075) !important; }
.t8-history-actions { gap: 10px !important; }
.t8-history-actions button { min-height: 36px !important; }
.t8-footer { text-align: center; opacity: .58; font-size: 12px; padding: 14px; }
@media (max-width: 900px) {
  .gradio-container main.fillable { padding: 16px 16px 118px !important; }
  .t8-header { align-items: flex-start; flex-direction: column; gap: 10px; }
  .t8-header-copy { text-align: left; }
  .t8-primary-grid { grid-template-columns: 1fr; }
  .t8-prompt-audio { min-height: 280px; }
  .t8-history-layout { flex-direction: column !important; }
  .t8-history-list,.t8-history-detail { min-width: 100% !important; width: 100% !important; }
  .t8-history-detail { position: static !important; }
}
@media (max-width: 560px) {
  .gradio-container main.fillable {
    padding: 10px 10px 104px !important;
    padding-bottom: 104px !important;
  }
  .t8-header { padding: 17px; border-radius: 14px; }
  .t8-header h1 { font-size: 26px !important; }
  .t8-actions { flex-direction: column !important; }
  .t8-desktop-toolbar { flex-direction: column !important; align-items: stretch !important; }
  .t8-action-dock {
    width: calc(100vw - 16px) !important;
    bottom: max(8px, env(safe-area-inset-bottom)) !important;
    flex-wrap: nowrap !important;
    padding: 10px !important;
  }
  .t8-action-dock > :first-child { display: none !important; }
  .t8-dock-progress-host { min-width: 120px !important; }
  .t8-dock-progress-copy span { display: none; }
  .t8-action-dock button {
    flex: 1 1 0 !important;
    width: auto !important;
    min-width: 0 !important;
  }
}
"""

TIMELINE_EDITOR_JS = r"""() => {
  if (window.__t8TimelineEditorInstalled) return [];
  window.__t8TimelineEditorInstalled = true;

  const setPayload = (payload) => {
    const host = document.querySelector('#t8-timeline-drag-payload');
    const input = host?.querySelector('textarea, input');
    if (!input) return;
    const proto = input.tagName === 'TEXTAREA'
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(input, JSON.stringify(payload));
    else input.value = JSON.stringify(payload);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  };

  const valuesFrom = (element, attributes) => {
    const values = [];
    for (const attribute of attributes) {
      const value = Number(element.getAttribute(attribute));
      if (Number.isFinite(value)) values.push(value);
    }
    return values;
  };

  document.addEventListener('pointerdown', (event) => {
    const bar = event.target.closest?.('.t8-timeline-bar');
    if (!bar || event.button !== 0) return;
    const timeline = bar.closest('.t8-timeline');
    const track = bar.closest('.t8-timeline-track');
    if (!timeline || !track) return;
    event.preventDefault();

    const totalMs = Math.max(1, Number(timeline.dataset.totalMs) || 1);
    const rect = track.getBoundingClientRect();
    const originalStart = Number(bar.dataset.startMs) || 0;
    const originalEnd = Number(bar.dataset.endMs) || originalStart + 1;
    const duration = Math.max(1, originalEnd - originalStart);
    const pointerStart = event.clientX;
    const requestedMode = event.target.closest('.t8-timeline-handle-start')
      ? 'resize_start'
      : event.target.closest('.t8-timeline-handle-end')
        ? 'resize_end'
        : 'move';
    const snapValues = [];
    timeline.querySelectorAll('.t8-timeline-bar, .t8-timeline-word').forEach((element) => {
      if (element === bar || (requestedMode === 'move' && bar.contains(element))) return;
      snapValues.push(...valuesFrom(element, ['data-snap-ms', 'data-snap-start-ms', 'data-snap-end-ms']));
    });
    const thresholdMs = totalMs * (Number(timeline.dataset.snapThresholdPx) || 12) / Math.max(1, rect.width);
    let currentStart = originalStart;
    let currentEnd = originalEnd;
    let snappedTo = null;
    let moved = false;

    const nearest = (candidate) => {
      let best = null;
      for (const value of snapValues) {
        const distance = Math.abs(value - candidate);
        if (!best || distance < best.distance) best = { value, distance };
      }
      return best && best.distance <= thresholdMs ? best : null;
    };

    const draw = () => {
      bar.style.left = `${100 * currentStart / totalMs}%`;
      bar.style.width = `${Math.max(0.4, 100 * (currentEnd - currentStart) / totalMs)}%`;
      bar.dataset.startMs = String(Math.round(currentStart));
      bar.dataset.endMs = String(Math.round(currentEnd));
      bar.title = `#${bar.dataset.index} · ${Math.round(currentStart)}–${Math.round(currentEnd)}ms` +
        (snappedTo === null ? '' : ` · 已吸附 ${Math.round(snappedTo)}ms`);
    };

    const onMove = (moveEvent) => {
      const deltaPx = moveEvent.clientX - pointerStart;
      if (Math.abs(deltaPx) >= 2) moved = true;
      const deltaMs = deltaPx * totalMs / Math.max(1, rect.width);
      snappedTo = null;
      if (requestedMode === 'resize_start') {
        currentStart = Math.max(0, Math.min(originalEnd - 50, originalStart + deltaMs));
        const snap = moveEvent.altKey ? null : nearest(currentStart);
        if (snap) { currentStart = snap.value; snappedTo = snap.value; }
      } else if (requestedMode === 'resize_end') {
        currentEnd = Math.min(totalMs, Math.max(originalStart + 50, originalEnd + deltaMs));
        const snap = moveEvent.altKey ? null : nearest(currentEnd);
        if (snap) { currentEnd = snap.value; snappedTo = snap.value; }
      } else {
        currentStart = Math.max(0, Math.min(totalMs - duration, originalStart + deltaMs));
        currentEnd = currentStart + duration;
        if (!moveEvent.altKey) {
          const startSnap = nearest(currentStart);
          const endSnap = nearest(currentEnd);
          const snap = !startSnap ? endSnap : !endSnap ? startSnap
            : startSnap.distance <= endSnap.distance ? startSnap : endSnap;
          if (snap) {
            const shift = snap === startSnap ? snap.value - currentStart : snap.value - currentEnd;
            currentStart += shift;
            currentEnd += shift;
            snappedTo = snap.value;
          }
        }
      }
      currentStart = Math.max(0, Math.min(currentStart, currentEnd - 50));
      currentEnd = Math.min(totalMs, Math.max(currentEnd, currentStart + 50));
      draw();
    };

    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      bar.classList.remove('t8-dragging');
      setPayload({
        index: Number(bar.dataset.index),
        start_ms: Math.round(currentStart),
        end_ms: Math.round(currentEnd),
        mode: moved ? requestedMode : 'select',
        snapped_to_ms: snappedTo === null ? null : Math.round(snappedTo),
      });
    };

    bar.classList.add('t8-dragging');
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp, { once: true });
    window.addEventListener('pointercancel', onUp, { once: true });
  });
  import('/api/confucius/assets/client.js').catch((error) => {
    console.error('Confucius live client failed to load', error);
  });
  return [];
}"""


# Gradio 5.45 opens multiple microphone streams per recording. Use its
# normal upload/playback path and keep capture scoped to the reference input.
REFERENCE_RECORDER_JS = Path(__file__).with_name("reference_recorder.js").read_text(encoding="utf-8")
DESKTOP_JS = f"() => {{ ({TIMELINE_EDITOR_JS})(); {REFERENCE_RECORDER_JS}\n }}"


class WaitForGradioUpload:
    """Send the upload result only once Gradio has finished moving the files."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] != "/gradio_api/upload"
        ):
            return await self.app(scope, receive, send)

        # On Windows a repeated upload can make os.rename fail because the
        # destination exists. Gradio 5.45 then copies in a Starlette background
        # task. Returning the path early lets WaveSurfer read a truncated WAV.
        # Hold only the small JSON reply. Request files still stream to disk.
        reply = []

        async def defer_reply(message):
            reply.append(message)

        await self.app(scope, receive, defer_reply)
        for message in reply:
            await send(message)


def reference_audio(label: str, elem_id: str, **kwargs) -> gr.Audio:
    audio = gr.Audio(label=label, elem_id=elem_id, sources=["upload"], type="filepath", **kwargs)
    gr.HTML(f"""
        <div class="t8-recorder" data-target="{elem_id}" role="group" aria-label="{label}录音">
          <button type="button" data-action="start">录音</button>
          <select aria-label="选择麦克风"><option value="">默认麦克风</option></select>
          <button type="button" data-action="pause" hidden>暂停</button>
          <button type="button" data-action="stop" hidden>停止并使用</button>
          <button type="button" data-action="cancel" hidden>取消</button>
          <output aria-live="polite"></output>
        </div>
    """)
    return audio


CONFUCIUS_LIVE_HTML = """
<section class="t8-live-shell" aria-label="Confucius4 实时字幕">
  <div class="t8-live-card">
    <h2>实时字幕 · Confucius4-R2T2</h2>
    <p>默认使用新的 Confucius4-R2T2 本地识别；不上传录音或文本。首次使用需安装独立组件并接受模型许可。原 Whisper 仍用于词级时间戳、阿拉伯语与安全回退。</p>
    <div class="t8-live-controls">
      <div class="t8-live-field"><label for="confucius-live-language">识别语言</label>
        <select id="confucius-live-language">
          <option>Auto</option><option>Chinese</option><option>English</option><option>Cantonese</option>
          <option>Japanese</option><option>Korean</option><option>German</option><option>French</option>
          <option>Russian</option><option>Portuguese</option><option>Spanish</option><option>Italian</option>
          <option value="Arabic">Arabic（仅音频文件，Whisper 回退）</option>
        </select>
      </div>
      <div class="t8-live-field"><label for="confucius-live-context">内容背景（可选）</label><input id="confucius-live-context" maxlength="4096" placeholder="例如：产品发布会，讨论语音模型和显卡"><small class="t8-live-help">帮助模型理解场景，不是待转写文字。</small></div>
      <div class="t8-live-field"><label for="confucius-live-hotwords">重点词 / 专有名词（可选）</label><input id="confucius-live-hotwords" maxlength="2048" placeholder="例如：孔子，IndexTTS, T8star-Aix"><small class="t8-live-help">适合人名、产品名和术语；中文、英文逗号都可以。</small></div>
    </div>
    <details style="margin-top:12px"><summary>高级分段参数</summary>
      <div class="t8-live-controls" style="margin-top:10px">
        <div class="t8-live-field"><label for="confucius-live-chunk">流式块长度（ms）</label><select id="confucius-live-chunk"><option>160</option><option selected>320</option><option>480</option><option>640</option></select></div>
        <div class="t8-live-field"><label for="confucius-live-min-segment">最短稳定段（秒）</label><select id="confucius-live-min-segment"><option>0</option><option>4</option><option selected>8</option></select></div>
      </div>
    </details>
  </div>
  <div class="t8-live-card">
    <h3>上传音频转写</h3>
    <p>支持浏览器可解码的 WAV、MP3、M4A/AAC、FLAC、OGG/WebM 等常见格式。文件只在本机浏览器解码并提交给 loopback 本地服务，不写入临时目录、不外传；最多 256 MiB / 30 分钟。复用上方语言、上下文和热词；阿拉伯语自动安全回退本地 Whisper。</p>
    <div class="t8-live-actions t8-live-controls">
      <input id="confucius-file-input" type="file" accept="audio/*,.wav,.mp3,.m4a,.aac,.flac,.ogg,.opus,.webm" aria-label="选择要转写的本地音频">
      <button id="confucius-file-transcribe" class="t8-live-primary">转写所选音频</button>
    </div>
  </div>
  <div class="t8-live-card">
    <div id="confucius-live-status" class="t8-live-status" data-tone="idle">正在检查组件…</div>
    <p id="confucius-component-summary"></p>
    <p><a href="/api/confucius/license-text" target="_blank" rel="noopener">先阅读 Confucius4-R2T2 模型许可全文</a>；接受记录只保存在本机用户数据目录。</p>
    <div class="t8-live-actions t8-live-controls">
      <button id="confucius-component-refresh" class="t8-live-secondary">重新检查组件</button>
      <button id="confucius-license-accept" class="t8-live-secondary" hidden>接受模型许可</button>
      <button id="confucius-live-start" class="t8-live-primary">开始实时识别</button>
      <button id="confucius-live-stop" class="t8-live-secondary" disabled>停止并完成</button>
      <button id="confucius-live-cancel" class="t8-live-secondary" disabled>取消</button>
    </div>
  </div>
  <div class="t8-live-card">
    <h3>稳定字幕 / 文件转写结果</h3>
    <div id="confucius-live-stable" class="t8-live-caption" aria-live="polite"></div>
    <div id="confucius-live-preview" class="t8-live-preview" aria-live="polite"></div>
    <div class="t8-live-actions t8-live-controls">
      <button id="confucius-live-copy" class="t8-live-secondary">复制文本</button>
      <button id="confucius-live-download" class="t8-live-secondary">下载 TXT</button>
      <button id="confucius-live-clear" class="t8-live-secondary">清理字幕</button>
    </div>
  </div>
</section>
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T8star-Aix IndexTTS 2.5 Desktop WebUI")
    parser.add_argument("--model_dir", required=True, help="External IndexTTS 2.5 model directory")
    parser.add_argument("--output_dir", required=True, help="User-writable output directory")
    parser.add_argument("--data_dir", help="Persistent Electron user-data directory")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--bf16", action="store_true", help="Enable BF16 inference on supported devices")
    parser.add_argument(
        "--precision",
        choices=["auto", "bfloat16", "float16", "float32"],
        default="auto",
        help="UnifiedVoice/GPT precision; auto prefers native BF16 then FP16",
    )
    parser.add_argument(
        "--reference-device",
        choices=["auto", "same", "cpu"],
        default="auto",
        help="Reference encoder placement; auto uses CPU on low-VRAM CUDA devices",
    )
    parser.add_argument(
        "--reuse-spk-cond-for-emo",
        action="store_true",
        help="Reuse speaker conditioning only for implicit default emotion",
    )
    parser.add_argument("--qwen_emo", action="store_true", help="Force QwenEmotion on low-VRAM GPUs")
    parser.add_argument("--acceleration", choices=MODES, default="off", help="Optional acceleration mode")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--api-default-voice",
        default=os.environ.get("T8STAR_INDEXTTS_API_DEFAULT_VOICE", ""),
        help="Default saved voice name or id used when an API request omits voice",
    )
    parser.add_argument(
        "--api-no-history",
        action="store_true",
        help="Do not append API generations to the desktop history",
    )
    parser.add_argument(
        "--api-cors-origin",
        action="append",
        default=[],
        help="Allowed browser origin for API requests; repeat for multiple origins",
    )
    return parser.parse_args()


def select_runtime_policy(
    force_bf16: bool = False,
    force_qwen_emo: bool = False,
    precision: str = "auto",
    reference_device: str = "auto",
) -> dict:
    """Choose precision and QwenEmotion loading from the available CUDA VRAM."""
    if not torch.cuda.is_available():
        return {
            "vram_gb": None,
            "low_vram": False,
            "use_bf16": False,
            "use_fp16": False,
            "precision": "float32",
            "reference_device": "cpu",
            "use_qwen_emo": True,
            "bf16_supported": False,
        }
    index = torch.cuda.current_device()
    vram_gb = torch.cuda.get_device_properties(index).total_memory / (1024 ** 3)
    low_vram = vram_gb < LOW_VRAM_THRESHOLD_GB
    try:
        if hasattr(torch.cuda, "device"):
            with torch.cuda.device(index):
                bf16_supported = bool(
                    torch.cuda.is_bf16_supported(including_emulation=False)
                )
        else:
            bf16_supported = bool(
                torch.cuda.is_bf16_supported(including_emulation=False)
            )
    except TypeError:
        try:
            bf16_supported = bool(torch.cuda.is_bf16_supported(index))
        except TypeError:
            bf16_supported = bool(torch.cuda.is_bf16_supported())
    requested_precision = str(precision or "auto").strip().lower()
    if force_bf16:
        requested_precision = "bfloat16"
    if requested_precision == "auto":
        selected_precision = "bfloat16" if bf16_supported else "float16"
    elif requested_precision == "bfloat16" and not bf16_supported:
        selected_precision = "float16"
    else:
        selected_precision = requested_precision
    requested_reference = str(reference_device or "auto").strip().lower()
    selected_reference = (
        "cpu"
        if requested_reference == "cpu"
        or (requested_reference == "auto" and low_vram)
        else f"cuda:{index}"
    )
    return {
        "vram_gb": vram_gb,
        "low_vram": low_vram,
        "use_bf16": selected_precision == "bfloat16",
        "use_fp16": selected_precision == "float16",
        "precision": selected_precision,
        "reference_device": selected_reference,
        "use_qwen_emo": bool(force_qwen_emo or not low_vram),
        "bf16_supported": bf16_supported,
    }


def validate_model_dir(model_dir: Path) -> None:
    required = list(OFFICIAL_MODEL_SIZES)
    missing = [item for item in required if not (model_dir / item).exists()]
    if missing:
        raise FileNotFoundError("Incomplete IndexTTS 2.5 model directory; missing: " + ", ".join(missing))
    mismatched = [
        item
        for item, expected_size in OFFICIAL_MODEL_SIZES.items()
        if (model_dir / item).stat().st_size != expected_size
    ]
    if mismatched:
        raise RuntimeError(
            "IndexTTS 2.5 model files are outdated or corrupt: " + ", ".join(mismatched)
        )


def history_path(output_dir: Path) -> Path:
    return output_dir / "history.jsonl"


def _history_raw_lines(output_dir: Path) -> list[str]:
    """Read one immutable JSONL snapshot and reuse it until the file changes."""

    path = history_path(output_dir)
    if not path.exists():
        return []
    cache_key = str(path.resolve())
    with HISTORY_LOCK:
        try:
            stat = path.stat()
            signature = (int(stat.st_mtime_ns), int(stat.st_size))
        except OSError:
            return []
        cached = HISTORY_RAW_CACHE.get(cache_key)
        if cached and cached[0] == signature:
            return cached[1]
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        HISTORY_RAW_CACHE[cache_key] = (signature, lines)
        return lines


def _history_record_id(item: dict, source_index: int) -> str:
    explicit_id = str(item.get("id") or "").strip()
    if explicit_id:
        return explicit_id
    record_seed = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{source_index}:{record_seed}").hex[:10]


def _history_attachment_path(output_dir: Path, value: object) -> str | None:
    """Return an existing history attachment only when it stays inside outputs."""

    raw_value = str(value or "").strip()
    if not raw_value:
        return None
    root = output_dir.resolve()
    candidate = Path(raw_value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return str(resolved)


def _history_duration(item: dict) -> float | None:
    performance = item.get("performance")
    if isinstance(performance, dict):
        try:
            return max(0.0, float(performance.get("audio_duration_seconds")))
        except (TypeError, ValueError):
            pass
    try:
        if item.get("duration_ms") is not None:
            return max(0.0, float(item["duration_ms"]) / 1000.0)
    except (TypeError, ValueError):
        pass
    return None


def _history_excerpt(value: object, limit: int = 64) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def normalize_history_item(
    output_dir: Path,
    item: dict,
    source_index: int,
    *,
    resolve_attachments: bool = True,
) -> dict:
    """Normalize both legacy JSONL rows and the current attachment-aware schema."""

    raw_attachments = item.get("attachments")
    if not isinstance(raw_attachments, dict):
        raw_attachments = {}
    attachment_candidates = {
        "audio": raw_attachments.get("audio") or item.get("file"),
        "archive": raw_attachments.get("archive") or item.get("archive_file"),
        "subtitle": raw_attachments.get("subtitle") or item.get("rewritten_srt_file"),
        "report": raw_attachments.get("report") or item.get("report_file"),
    }
    listed_paths = [str(value).strip() for value in attachment_candidates.values() if str(value or "").strip()]
    attachments = {}
    unsafe_paths = []
    if resolve_attachments:
        attachments = {
            name: resolved
            for name, value in attachment_candidates.items()
            if (resolved := _history_attachment_path(output_dir, value)) is not None
        }
        root = output_dir.resolve()
        for raw_value in listed_paths:
            candidate = Path(raw_value).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            try:
                if not candidate.resolve().is_relative_to(root):
                    unsafe_paths.append(raw_value)
            except (OSError, RuntimeError, ValueError):
                unsafe_paths.append(raw_value)

    language = str(item.get("language") or "").strip().upper()
    kind = str(item.get("kind") or "").strip().lower()
    if kind not in {"single", "dialogue"}:
        kind = "dialogue" if language == "MULTI" or "多角色配音" in str(item.get("text") or "") else "single"
    created_at = str(item.get("created_at") or "")
    original_text = str(item.get("text") or "")
    resolved_text = str(item.get("resolved_text", original_text) or original_text)
    record_id = _history_record_id(item, source_index)
    duration = _history_duration(item)
    try:
        schema_version = max(1, int(item.get("schema_version") or 1))
    except (TypeError, ValueError):
        schema_version = 1
    listed_names = {
        name for name, value in attachment_candidates.items() if str(value or "").strip()
    }
    missing_names = listed_names.difference(attachments)
    if not resolve_attachments:
        status = "未检查"
        status_detail = "附件状态将在显示详情时检查"
    elif attachment_candidates.get("audio") and "audio" not in attachments:
        audio_value = str(attachment_candidates.get("audio") or "").strip()
        audio_unsafe = audio_value in unsafe_paths
        status = "主音频不可用" if audio_unsafe else "主音频缺失"
        status_detail = (
            "主音频不在当前输出目录，已禁止打开和下载"
            if audio_unsafe
            else "主音频已移动或删除"
        )
        if attachments:
            status_detail += f"；仍有 {len(attachments)} 个其他附件可下载"
    elif attachments and missing_names:
        status = "部分缺失"
        status_detail = f"{len(attachments)} 个文件可用，{len(missing_names)} 个附件缺失或不可用"
    elif attachments:
        status = "可用"
        status_detail = f"{len(attachments)} 个文件可用"
    elif unsafe_paths:
        status = "路径不可用"
        status_detail = "历史文件不在当前输出目录内，已禁止打开和下载"
    elif listed_paths:
        status = "文件缺失"
        status_detail = "历史记录仍在，但对应文件已移动或删除"
    else:
        status = "无附件"
        status_detail = "这条旧历史没有记录结果文件"
    return {
        "id": record_id,
        "schema_version": schema_version,
        "created_at": created_at,
        "kind": kind,
        "kind_label": "多角色 / 批量" if kind == "dialogue" else "单句生成",
        "language": language or "—",
        "duration_factor": item.get("duration_factor", "—"),
        "emotion_mode": str(item.get("emotion_mode") or "—"),
        "text": original_text,
        "resolved_text": resolved_text,
        "metrics": str(item.get("metrics") or ""),
        "performance": item.get("performance") if isinstance(item.get("performance"), dict) else {},
        "duration_seconds": duration,
        "attachments": attachments,
        "status": status,
        "status_detail": status_detail,
        "title": _history_excerpt(item.get("title") or original_text or "未命名生成"),
    }


def load_history_items(output_dir: Path, limit: int = 500) -> list[dict]:
    items: list[dict] = []
    raw_lines = _history_raw_lines(output_dir)
    for source_index in range(len(raw_lines) - 1, -1, -1):
        raw_line = raw_lines[source_index]
        try:
            item = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        try:
            items.append(normalize_history_item(output_dir, item, source_index))
        except (OSError, TypeError, ValueError):
            continue
        if len(items) >= max(1, int(limit or 1)):
            break
    return items


def history_record_count(output_dir: Path) -> int:
    count = 0
    for raw_line in _history_raw_lines(output_dir):
        try:
            item = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            count += 1
    return count


def _history_item_matches(item: dict, query: str, kind: str, language: str) -> bool:
    needle = str(query or "").strip().casefold()
    kind = str(kind or "all").strip().lower()
    language = str(language or "all").strip().upper()
    if kind != "all" and item["kind"] != kind:
        return False
    if language != "ALL" and item["language"] != language:
        return False
    if not needle:
        return True
    searchable = " ".join(
        str(item.get(key) or "")
        for key in ("created_at", "kind_label", "language", "title", "text", "resolved_text", "emotion_mode")
    ).casefold()
    return needle in searchable


def query_history_items(
    output_dir: Path,
    query: str = "",
    kind: str = "all",
    language: str = "all",
    limit: int = 50,
) -> list[dict]:
    """Scan metadata newest-first and resolve files only for visible matches."""

    matches: list[dict] = []
    raw_lines = _history_raw_lines(output_dir)
    for source_index in range(len(raw_lines) - 1, -1, -1):
        try:
            raw_item = json.loads(raw_lines[source_index])
        except json.JSONDecodeError:
            continue
        if not isinstance(raw_item, dict):
            continue
        try:
            metadata = normalize_history_item(
                output_dir,
                raw_item,
                source_index,
                resolve_attachments=False,
            )
            if not _history_item_matches(metadata, query, kind, language):
                continue
            matches.append(normalize_history_item(output_dir, raw_item, source_index))
        except (OSError, TypeError, ValueError):
            continue
        if len(matches) >= max(1, int(limit or 1)):
            break
    return matches


def filter_history_items(
    items: list[dict],
    query: str = "",
    kind: str = "all",
    language: str = "all",
    limit: int = 50,
) -> list[dict]:
    filtered: list[dict] = []
    for item in items:
        if not _history_item_matches(item, query, kind, language):
            continue
        filtered.append(item)
        if len(filtered) >= max(1, int(limit or 1)):
            break
    return filtered


def history_table_rows(items: list[dict]) -> list[list[object]]:
    rows: list[list[object]] = []
    for item in items:
        duration = item.get("duration_seconds")
        duration_text = f"{float(duration):.2f}s" if duration is not None else "—"
        rows.append([
            item["id"],
            item["created_at"] or "—",
            item["kind_label"],
            item["language"],
            item["title"],
            duration_text,
            item["status"],
        ])
    return rows


def load_history(
    output_dir: Path,
    limit: int = 50,
    query: str = "",
    kind: str = "all",
    language: str = "all",
) -> list[list[object]]:
    return history_table_rows(query_history_items(output_dir, query, kind, language, limit))


def history_item_by_id(output_dir: Path, record_id: object) -> dict | None:
    wanted = str(record_id or "").strip()
    if not wanted:
        return None
    raw_lines = _history_raw_lines(output_dir)
    for source_index in range(len(raw_lines) - 1, -1, -1):
        try:
            raw_item = json.loads(raw_lines[source_index])
        except json.JSONDecodeError:
            continue
        if not isinstance(raw_item, dict) or _history_record_id(raw_item, source_index) != wanted:
            continue
        try:
            return normalize_history_item(output_dir, raw_item, source_index)
        except (OSError, TypeError, ValueError):
            return None
    return None


def append_history(output_dir: Path, item: dict) -> None:
    path = history_path(output_dir)
    with HISTORY_LOCK:
        with path.open("a", encoding="utf-8") as history_file:
            history_file.write(json.dumps(item, ensure_ascii=False) + "\n")
        HISTORY_RAW_CACHE.pop(str(path.resolve()), None)


def generated_download_update(path_value):
    """Keep explicit downloads usable even when an audio preview cannot render."""

    candidate = str(path_value or "").strip()
    available = bool(candidate) and Path(candidate).is_file()
    return gr.update(value=candidate if available else None, interactive=available)


def append_history_best_effort(output_dir: Path, item: dict) -> str:
    """History metadata must not invalidate an audio file that was already saved."""

    try:
        append_history(output_dir, item)
        return ""
    except (OSError, TypeError, ValueError) as exc:
        traceback.print_exc()
        return f"历史记录写入失败（音频仍可下载）：{str(exc).strip() or type(exc).__name__}"


def load_history_best_effort(output_dir: Path) -> list[list[object]]:
    """Keep returning generated files if the optional history refresh fails."""

    try:
        return load_history(output_dir)
    except (OSError, TypeError, ValueError):
        traceback.print_exc()
        return []


def pronunciation_dictionary_path(data_dir: Path) -> Path:
    return data_dir / DICTIONARY_FILENAME


def load_pronunciation_rows(data_dir: Path) -> list[list[object]]:
    try:
        return entries_to_rows(load_dictionary(pronunciation_dictionary_path(data_dir)))
    except (OSError, ValueError):
        traceback.print_exc()
        return []


def pronunciation_entry_choices(rows) -> list[tuple[str, str]]:
    """Build stable dropdown choices for the read-only dictionary preview."""

    return [
        (f"{index + 1}. {entry.term} · {entry.language} · {entry.reading}", str(index))
        for index, entry in enumerate(entries_from_rows(rows))
    ]


def upsert_pronunciation_entry(
    rows,
    selected_index,
    term: str,
    language: str,
    reading: str,
    enabled: bool,
    case_sensitive: bool,
    *,
    pinyin_vocab_path: str | Path | None = None,
) -> tuple[list[list[object]], str, tuple[str, ...]]:
    """Validate and add/update one dictionary entry from dropdown-based controls."""

    entries = entries_from_rows(rows)
    term = str(term or "").strip()
    language = str(language or "ZH").strip().upper()
    if not term:
        raise PronunciationValidationError("文字/词语不能为空。")
    if language not in DICTIONARY_LANGUAGES:
        raise PronunciationValidationError(f"不支持的词典语言：{language}")
    normalized, warnings, errors = validate_reading(
        reading,
        language,
        pinyin_vocab_path=pinyin_vocab_path,
    )
    if errors:
        raise PronunciationValidationError("；".join(errors))

    index: int | None = None
    if selected_index not in (None, ""):
        try:
            index = int(selected_index)
        except (TypeError, ValueError) as exc:
            raise ValueError("所选词条序号无效，请重新选择。") from exc
        if index < 0 or index >= len(entries):
            raise ValueError("所选词条已不存在，请重新选择。")

    for current_index, current in enumerate(entries):
        if current_index == index:
            continue
        if current.language == language and current.term.casefold() == term.casefold():
            raise PronunciationValidationError(f"词典中已存在 {term}（{language}）。")

    entry = PronunciationEntry(
        term=term,
        reading=normalized,
        language=language,
        enabled=bool(enabled),
        case_sensitive=bool(case_sensitive),
    )
    if index is None:
        entries.append(entry)
        index = len(entries) - 1
    else:
        entries[index] = entry
    return entries_to_rows(entries), str(index), warnings


def delete_pronunciation_entry(rows, selected_index) -> list[list[object]]:
    entries = entries_from_rows(rows)
    if selected_index in (None, ""):
        raise ValueError("请先从“已有词条”列表选择要删除的记录。")
    try:
        index = int(selected_index)
    except (TypeError, ValueError) as exc:
        raise ValueError("所选词条序号无效，请重新选择。") from exc
    if index < 0 or index >= len(entries):
        raise ValueError("所选词条已不存在，请重新选择。")
    del entries[index]
    return entries_to_rows(entries)


def render_dialogue_dock_progress(
    completed: int = 0,
    total: int = 0,
    phase: str = "就绪",
    detail: str = "等待开始生成",
) -> str:
    """Render persistent, accessible progress for the fixed dialogue action dock."""

    safe_total = max(0, int(total or 0))
    safe_completed = max(0, min(int(completed or 0), safe_total)) if safe_total else 0
    percent = round(safe_completed * 100 / safe_total) if safe_total else 0
    phase_text = html_lib.escape(str(phase or "处理中"))
    detail_text = html_lib.escape(str(detail or ""))
    return (
        '<div class="t8-dock-progress" role="progressbar" '
        f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percent}">'
        '<div class="t8-dock-progress-copy">'
        f'<strong>{phase_text} · {percent}%</strong>'
        f'<span title="{detail_text}">{detail_text}</span>'
        '</div>'
        f'<progress max="100" value="{percent}">{percent}%</progress>'
        '</div>'
    )


def render_reference_quality_summary(quality: dict | None = None, *, prepared: bool = False) -> str:
    """Render a compact always-visible summary; detailed diagnostics stay collapsed."""

    if not quality:
        return (
            '<div class="t8-reference-summary">'
            '<strong>智能参考音频助手</strong>'
            '<span>选择音色后自动检测；详细裁剪与波形按需展开</span>'
            '</div>'
        )
    score = max(0, min(100, int(quality.get("score") or 0)))
    grade = str(quality.get("grade") or "未知")
    state_class = "good" if score >= 85 else "warn" if score >= 65 else "bad"
    duration = float(quality.get("duration_seconds") or 0.0)
    snr = float(quality.get("snr_estimate_db") or 0.0)
    issues = [str(item) for item in quality.get("issues") or []]
    issue_text = "；".join(issues[:2]) if issues else "未发现明显质量问题"
    prefix = "已自动裁剪 · " if prepared else "原始参考 · "
    return (
        f'<div class="t8-reference-summary {state_class}">'
        f'<strong>{prefix}{score}/100 · {html_lib.escape(grade)}</strong>'
        f'<span>{duration:.1f}s · 估算 SNR {snr:.1f}dB</span>'
        f'<span>{html_lib.escape(issue_text)}</span>'
        '</div>'
    )


def build_app(
    tts: IndexTTS2,
    output_dir: Path,
    data_dir: Path,
    verbose: bool,
    acceleration_report: str = "",
    acceleration_summary: str = "",
    fallback_factory=None,
    model_factory=None,
    model_lifecycle: DesktopModelLifecycle | None = None,
) -> gr.Blocks:
    dictionary_file = pronunciation_dictionary_path(data_dir)
    text_normalization_notice = format_text_normalization_notice(
        probe_text_normalization()
    )
    qwen_emotion_available = getattr(tts, "qwen_emo", object()) is not None
    exact_vocab_candidates = (
        Path(__file__).resolve().parent / "checkpoints" / "pinyin.vocab",
        Path(__file__).resolve().parent / "indextts" / "pinyin.vocab",
    )
    exact_vocab_path = next((path for path in exact_vocab_candidates if path.is_file()), None)
    voice_library = VoiceLibrary(data_dir)
    candidate_workspace = CandidateWorkspace(data_dir, output_dir)
    queue_notice = ""
    queue_path = data_dir / "task_queue.json"
    try:
        job_queue = DesktopJobQueue(queue_path)
    except ValueError as exc:
        backup = queue_path.with_name(
            f"task_queue.corrupt-{time.strftime('%Y%m%d-%H%M%S')}.json"
        )
        if queue_path.exists():
            queue_path.replace(backup)
            queue_notice = f"旧队列损坏，已备份到 {backup.name}：{exc}"
        job_queue = DesktopJobQueue(queue_path)
    audiocpp_initial_status = audiocpp_component_status(data_dir)
    runtime_fallback_used = False
    runtime_fallback_note = ""
    initial_tts = tts
    lifecycle = model_lifecycle or DesktopModelLifecycle(
        initial_tts, model_factory or (lambda: initial_tts)
    )
    memory_policy_path = data_dir / "memory_policy.json"
    memory_policy_defaults = {
        "release_after_generation": False,
        "idle_seconds": 600.0,
        "recycle_after_generations": 0,
    }
    try:
        stored_memory_policy = json.loads(memory_policy_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, json.JSONDecodeError):
        stored_memory_policy = {}

    def memory_policy_number(name, default, *, minimum, maximum, integer=False):
        try:
            value = float(stored_memory_policy.get(name, default))
        except (TypeError, ValueError, OverflowError):
            value = float(default)
        value = max(float(minimum), min(float(maximum), value))
        return int(value) if integer else value

    memory_policy = {
        "release_after_generation": bool(
            stored_memory_policy.get("release_after_generation", memory_policy_defaults["release_after_generation"])
        ),
        "idle_seconds": memory_policy_number(
            "idle_seconds",
            memory_policy_defaults["idle_seconds"],
            minimum=0,
            maximum=86400,
        ),
        "recycle_after_generations": memory_policy_number(
            "recycle_after_generations",
            memory_policy_defaults["recycle_after_generations"],
            minimum=0,
            maximum=1000,
            integer=True,
        ),
    }
    lifecycle.schedule_idle(memory_policy["idle_seconds"])

    def save_memory_policy() -> None:
        memory_policy_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = memory_policy_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(memory_policy, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(memory_policy_path)

    def ensure_model():
        nonlocal tts
        tts = lifecycle.get()
        return tts

    def apply_memory_policy() -> dict:
        nonlocal tts
        report = lifecycle.after_generation(**memory_policy)
        if not report.get("loaded"):
            tts = None
        return report

    def update_memory_policy_event(release_after, idle_seconds, recycle_after):
        try:
            idle_value = max(0.0, min(86400.0, float(idle_seconds)))
            recycle_value = max(0, min(1000, int(recycle_after)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise gr.Error("显存策略必须填写有效数字。") from exc
        memory_policy.update(
            release_after_generation=bool(release_after),
            idle_seconds=idle_value,
            recycle_after_generations=recycle_value,
        )
        save_memory_policy()
        lifecycle.schedule_idle(memory_policy["idle_seconds"])
        return json.dumps(
            {"policy": memory_policy, "runtime": lifecycle.status()},
            ensure_ascii=False,
            indent=2,
        )

    def release_model_event():
        nonlocal tts
        report = lifecycle.release("manual")
        tts = None
        return json.dumps(report, ensure_ascii=False, indent=2)

    def refresh_model_status_event():
        return json.dumps(
            {"policy": memory_policy, "runtime": lifecycle.status()},
            ensure_ascii=False,
            indent=2,
        )

    reference_cache_root = data_dir / "reference_condition_cache"

    def _reference_cache():
        active = getattr(tts, "reference_condition_cache", None) if tts is not None else None
        return active or ReferenceConditionCache(reference_cache_root)

    def refresh_reference_cache_event():
        return json.dumps(
            {
                "cache": _reference_cache().status(),
                "explanation": (
                    "hits/misses 是本次已加载模型的会话统计；entries/bytes 是磁盘实时状态。"
                    "清理只删除本整合包 reference_condition_cache 下的 safetensors。"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )

    def clear_reference_cache_event():
        cache = _reference_cache()
        before = cache.status()
        removed = cache.clear()
        return json.dumps(
            {
                "action": "clear_reference_condition_cache",
                "removed_entries": removed,
                "before": before,
                "after": cache.status(),
            },
            ensure_ascii=False,
            indent=2,
        )

    def execute_with_runtime_fallback(callback, *, initial_error=None):
        """Retry once with a freshly loaded normal model after optional acceleration fails."""

        nonlocal tts, runtime_fallback_used, runtime_fallback_note
        ensure_model()
        if initial_error is None:
            try:
                return callback(), runtime_fallback_note
            except Exception as exc:
                initial_error = exc
        exc = initial_error
        if exc is not None:
            if fallback_factory is None or runtime_fallback_used:
                raise exc
            runtime_fallback_note = (
                f"可选加速运行失败：{describe_acceleration_failure(exc)}；"
                "已释放加速模型、重载普通模式并自动重试。"
            )
            print(">> " + runtime_fallback_note, flush=True)
            traceback.print_exception(type(exc), exc, exc.__traceback__)
            lifecycle.release("acceleration_fallback")
            tts = None
            try:
                tts = fallback_factory()
            except Exception as fallback_exc:
                raise RuntimeError(
                    runtime_fallback_note
                    + f" 普通模式重载也失败：{type(fallback_exc).__name__}: {fallback_exc}"
                ) from fallback_exc
            lifecycle.replace(tts)
            runtime_fallback_used = True
            result = callback()
        return result, runtime_fallback_note

    @contextmanager
    def safe_gpt_acceleration(sampling_values: dict, plan=None):
        ensure_model()
        engine = getattr(getattr(tts, "gpt", None), "accel_engine", None)
        compatible = bool(
            sampling_values.get("do_sample")
            and float(sampling_values.get("top_p", 0)) == 1.0
            and int(sampling_values.get("top_k") or 0) == 0
            and int(sampling_values.get("num_beams", 1)) == 1
            and float(sampling_values.get("repetition_penalty", 1)) == 1.0
            and float(sampling_values.get("length_penalty", 0)) == 0.0
        )
        guarded = False
        disabled = engine is not None and not compatible
        if disabled:
            tts.gpt.accel_engine = None
        try:
            yield disabled, guarded
        finally:
            if disabled:
                tts.gpt.accel_engine = engine

    def parse_rows(rows, language: str = "ZH") -> list[PronunciationEntry]:
        return entries_from_rows(rows, language)

    def validate_entries(entries: list[PronunciationEntry]) -> tuple[list[str], list[str]]:
        warnings: list[str] = []
        errors: list[str] = []
        for entry in entries:
            if not entry.term:
                errors.append("词典包含空文字项。")
                continue
            _reading, item_warnings, item_errors = validate_reading(
                entry.reading,
                entry.language,
                pinyin_vocab_path=exact_vocab_path,
            )
            warnings.extend(f"{entry.term}：{message}" for message in item_warnings)
            errors.extend(f"{entry.term}：{message}" for message in item_errors)
        return list(dict.fromkeys(warnings)), list(dict.fromkeys(errors))

    def dictionary_status(entries: list[PronunciationEntry], prefix: str = "") -> str:
        warnings, errors = validate_entries(entries)
        lines = [f"{prefix}当前共 {len(entries)} 条发音词典记录。".strip()]
        if exact_vocab_path is None:
            lines.append("中文拼音按合法音节结构校验；未发现可选的官方精确词表。")
        if warnings:
            lines.append("警告：")
            lines.extend(f"- {message}" for message in warnings)
        if errors:
            lines.append("需要修正：")
            lines.extend(f"- {message}" for message in errors)
        return "\n".join(lines)

    def save_dictionary_event(rows):
        entries = parse_rows(rows)
        save_dictionary(dictionary_file, entries)
        return dictionary_status(entries, "已保存。")

    def dictionary_editor_values(entry: PronunciationEntry | None = None):
        if entry is None:
            return "", "ZH", "", True, True
        return (
            entry.term,
            entry.language,
            entry.reading,
            entry.enabled,
            entry.case_sensitive,
        )

    def dictionary_table_and_editor(entries: list[PronunciationEntry], message: str):
        rows = entries_to_rows(entries)
        return (
            rows,
            gr.update(choices=pronunciation_entry_choices(rows), value=None),
            *dictionary_editor_values(),
            dictionary_status(entries, message),
        )

    def import_dictionary_event(uploaded_path: str | None):
        if not uploaded_path:
            raise gr.Error("请先选择 YAML 或 JSON 发音词典。")
        try:
            entries = load_dictionary(uploaded_path)
        except Exception as exc:
            raise gr.Error(f"词典导入失败：{exc}") from exc
        save_dictionary(dictionary_file, entries)
        return dictionary_table_and_editor(entries, "已导入并保存。")

    def export_dictionary_event(rows):
        entries = parse_rows(rows)
        save_dictionary(dictionary_file, entries)
        export_path = data_dir / "exports" / "T8star-Aix-IndexTTS25-pronunciation.yaml"
        save_dictionary(export_path, entries)
        return str(export_path), dictionary_status(entries, "已保存并导出。")

    def load_examples_event():
        return dictionary_table_and_editor(
            SAMPLE_PRONUNCIATION_ENTRIES,
            "已载入中英日示例，点击“保存词典”后持久化。",
        )

    def select_dictionary_entry_event(rows, selected_index):
        entries = parse_rows(rows)
        if selected_index in (None, ""):
            return (*dictionary_editor_values(), "请选择已有词条，或直接填写新词条。")
        try:
            entry = entries[int(selected_index)]
        except (ValueError, TypeError, IndexError) as exc:
            raise gr.Error("所选词条已不存在，请重新选择。") from exc
        return (
            *dictionary_editor_values(entry),
            f"正在编辑：{entry.term}（{entry.language}）。修改后点击“添加/更新到表格”，再保存词典。",
        )

    def upsert_dictionary_entry_event(
        rows,
        selected_index,
        term,
        entry_language,
        reading,
        enabled,
        case_sensitive,
    ):
        try:
            updated_rows, updated_index, warnings = upsert_pronunciation_entry(
                rows,
                selected_index,
                term,
                entry_language,
                reading,
                enabled,
                case_sensitive,
                pinyin_vocab_path=exact_vocab_path,
            )
        except (PronunciationValidationError, ValueError) as exc:
            raise gr.Error(f"词条无法加入：{exc}") from exc
        entry = parse_rows(updated_rows)[int(updated_index)]
        status = "词条已加入表格，尚未持久保存。"
        if warnings:
            status += " 警告：" + "；".join(warnings)
        return (
            updated_rows,
            gr.update(
                choices=pronunciation_entry_choices(updated_rows),
                value=updated_index,
            ),
            *dictionary_editor_values(entry),
            status,
        )

    def delete_dictionary_entry_event(rows, selected_index):
        try:
            updated_rows = delete_pronunciation_entry(rows, selected_index)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        entries = parse_rows(updated_rows)
        return (
            updated_rows,
            gr.update(choices=pronunciation_entry_choices(updated_rows), value=None),
            *dictionary_editor_values(),
            f"已从表格删除词条；当前剩余 {len(entries)} 条，点击“保存词典”后持久化。",
        )

    def clear_dictionary_editor_event():
        return (
            gr.update(value=None),
            *dictionary_editor_values(),
            "已切换为新增词条模式。填写后点击“添加/更新到表格”。",
        )

    def fill_chinese_pronunciation_example_event():
        return (
            SAMPLE_PRONUNCIATION_TEXT,
            "ZH",
            "已填入中文多音字示例。上传参考音频后可直接生成；也可点击“预览最终发音文本”检查。",
        )

    def search_dictionary_event(rows, query: str):
        entries = parse_rows(rows)
        query = str(query or "").strip().casefold()
        if query:
            entries = [
                entry
                for entry in entries
                if query in entry.term.casefold() or query in entry.reading.casefold()
            ]
        if not entries:
            return "未找到匹配词条。"
        lines = ["| 文字/词语 | 语言 | 读音 | 启用 |", "|---|---|---|---|"]
        for entry in entries[:50]:
            term = entry.term.replace("|", "\\|")
            reading = entry.reading.replace("|", "\\|")
            lines.append(f"| {term} | {entry.language} | {reading} | {'是' if entry.enabled else '否'} |")
        if len(entries) > 50:
            lines.append(f"\n仅显示前 50 条，共 {len(entries)} 条匹配。")
        return "\n".join(lines)

    def insert_annotation_event(text: str, term: str, reading: str, annotation_lang: str):
        term = str(term or "").strip()
        try:
            annotation, warnings = make_annotation(
                term,
                reading,
                annotation_lang,
                pinyin_vocab_path=exact_vocab_path,
            )
        except PronunciationValidationError as exc:
            raise gr.Error(str(exc)) from exc
        source = str(text or "")
        cursor = 0
        updated = None
        for match in ANNOTATION_PATTERN.finditer(source):
            position = source.find(term, cursor, match.start())
            if position >= 0:
                updated = source[:position] + annotation + source[position + len(term) :]
                break
            cursor = match.end()
        if updated is None:
            position = source.find(term, cursor)
            if position >= 0:
                updated = source[:position] + annotation + source[position + len(term) :]
            else:
                updated = f"{source.rstrip()}\n{annotation}".lstrip()
        message = f"已插入 {annotation}。"
        if warnings:
            message += "\n" + "\n".join(f"- {item}" for item in warnings)
        return updated, message

    def preview_pronunciation_event(text: str, language: str, rows):
        result = process_pronunciation_text(
            text,
            language,
            parse_rows(rows, language),
            strict=False,
            pinyin_vocab_path=exact_vocab_path,
        )
        return result.text, format_pronunciation_report(result)

    def preview_segments_event(
        text: str,
        language: str,
        pronunciation_rows,
        text_normalization: bool,
        segmentation_mode: str,
        max_tokens: int,
        pause_preset: str,
        comma_pause_ms: int,
        sentence_pause_ms: int,
        paragraph_pause_ms: int,
    ):
        ensure_model()
        source = str(text or "").strip()
        if not source:
            raise gr.Error("请先输入需要预览的文本。")
        try:
            pronunciation_result = process_pronunciation_text(
                source,
                language,
                parse_rows(pronunciation_rows, language),
                strict=False,
                pinyin_vocab_path=exact_vocab_path,
            )
        except PronunciationValidationError as exc:
            raise gr.Error(f"发音标注校验失败：{exc}") from exc
        normalized_text = normalize_preflight_text(
            tts,
            pronunciation_result.text,
            language,
            bool(text_normalization),
        )
        plan = build_desktop_plan(
            tts,
            normalized_text,
            language,
            segmentation_mode,
            int(max_tokens),
            pause_preset,
            int(comma_pause_ms),
            int(sentence_pause_ms),
            int(paragraph_pause_ms),
        )
        rows = preflight_plan_rows(plan)
        estimated_seconds = sum(float(row[3]) for row in rows) + plan.total_pause_ms / 1000
        risky = sum(1 for row in rows if str(row[4]).startswith(("中", "高")))
        return rows, normalized_text, (
            f"共 {len(plan.segments)} 个 Token 分段 / {len(plan.chunks)} 个停顿语音块；"
            f"有效上限 {plan.max_tokens} Token，外加停顿 {plan.total_pause_ms}ms；"
            f"预计总时长约 {estimated_seconds:.1f}s，需留意 {risky} 段。"
            "预计时长仅用于生成前排查，最终时长以实际音频为准。"
        )

    def apply_preflight_text_event(preflight_text):
        value = str(preflight_text or "").strip()
        if not value:
            raise gr.Error("请先运行长文本预检。")
        return value, "已把预检文本应用到正文；可继续编辑，确认后再生成。"

    def change_emotion_mode(mode: int):
        return (
            gr.update(visible=mode == 1),
            gr.update(visible=mode == 2),
            gr.update(visible=mode == 3),
            gr.update(visible=mode in (1, 2, 3)),
        )

    def sync_single_downloads_event(path_value):
        return generated_download_update(path_value), generated_download_update(path_value)

    def sync_audiocpp_download_event(path_value):
        return generated_download_update(path_value)

    def generate(
        prompt_audio: str,
        text: str,
        language: str,
        duration_factor: float,
        emotion_mode: int,
        emotion_audio: str,
        emotion_weight: float,
        emotion_text: str,
        random_emotion: bool,
        pronunciation_rows,
        pronunciation_strict: bool,
        quality_retry_count,
        quality_asr_backend,
        quality_asr_model,
        quality_asr_device,
        quality_threshold,
        *values,
        progress=gr.Progress(),
    ):
        generation_cancellation.begin()
        ensure_model()
        if not prompt_audio:
            raise gr.Error("请先从已保存音色库选择角色，或上传/录制音色参考音频。")
        text = (text or "").strip()
        if not text:
            raise gr.Error("请输入需要合成的文本。")
        duration_factor = float(duration_factor)
        if not 0.5 <= duration_factor <= 2.0:
            raise gr.Error("时长系数必须在 0.5 到 2.0 之间。")

        try:
            pronunciation_entries = parse_rows(pronunciation_rows, language)
            pronunciation_result = process_pronunciation_text(
                text,
                language,
                pronunciation_entries,
                strict=bool(pronunciation_strict),
                pinyin_vocab_path=exact_vocab_path,
            )
        except PronunciationValidationError as exc:
            raise gr.Error(f"发音标注校验失败：{exc}") from exc
        save_dictionary(dictionary_file, pronunciation_entries)
        resolved_text = pronunciation_result.text

        vector_values = list(values[:8])
        advanced_values = values[8:]
        (
            do_sample,
            temperature,
            top_p,
            top_k,
            num_beams,
            repetition_penalty,
            length_penalty,
            max_mel_tokens,
            seed,
            diffusion_steps,
            inference_cfg_rate,
            cfm_temperature,
            stream_preview,
            segmentation_mode,
            max_text_tokens,
            segment_silence_ms,
            pause_preset,
            comma_pause_ms,
            sentence_pause_ms,
            paragraph_pause_ms,
            text_normalization,
            target_duration_mode,
            target_duration_seconds,
            postprocess_preset,
            postprocess_strength,
        ) = advanced_values

        seed = int(seed)
        retry_count = max(0, int(quality_retry_count or 0))
        diffusion_steps = int(diffusion_steps)
        inference_cfg_rate = float(inference_cfg_rate)
        cfm_temperature = float(cfm_temperature)
        if not 0 <= seed <= 0xFFFFFFFF:
            raise gr.Error("随机种子必须在 0 到 4294967295 之间。")
        if not 5 <= diffusion_steps <= 100:
            raise gr.Error("CFM 扩散步数必须在 5 到 100 之间。")
        if not 0 <= inference_cfg_rate <= 1.5:
            raise gr.Error("CFM 引导强度必须在 0 到 1.5 之间。")
        if not 0.1 <= cfm_temperature <= 1.5:
            raise gr.Error("CFM 温度必须在 0.1 到 1.5 之间。")

        if emotion_mode == 1 and not emotion_audio:
            raise gr.Error("情感参考音频模式需要上传情感参考音频。")

        emo_vector = None
        if emotion_mode == 2:
            emo_vector = tts.normalize_emo_vec(vector_values, apply_bias=True)

        target = output_dir / f"tts_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.wav"
        sampling_values = {
            "do_sample": bool(do_sample),
            "top_p": float(top_p),
            "top_k": int(top_k),
            "num_beams": int(num_beams),
            "repetition_penalty": float(repetition_penalty),
            "length_penalty": float(length_penalty),
        }
        plan = build_desktop_plan(
            tts,
            resolved_text,
            language,
            str(segmentation_mode),
            int(max_text_tokens),
            str(pause_preset),
            int(comma_pause_ms),
            int(sentence_pause_ms),
            int(paragraph_pause_ms),
        )
        target_duration_seconds = float(target_duration_seconds or 0)
        if target_duration_mode != "off" and not 0.1 <= target_duration_seconds <= 3600:
            raise gr.Error("启用目标时长时，目标时长必须在 0.1–3600 秒。")
        performance_measurement = start_runtime_measurement()
        accel_disabled = False
        cache_risk_guarded = False
        long_text_guard_reports: list[dict] = []
        segment_rate_guard_reports: list[dict] = []
        selected_segment_session: dict | None = None
        segment_manifest_path: Path | None = None

        def result_to_waveform(result):
            if not isinstance(result, tuple) or len(result) != 2:
                raise RuntimeError("IndexTTS 返回了无法识别的音频结果。")
            sample_rate, raw = result
            tensor = torch.as_tensor(raw).detach().cpu()
            if tensor.ndim == 1:
                tensor = tensor.unsqueeze(0)
            elif tensor.ndim == 2 and tensor.shape[-1] == 1:
                tensor = tensor.transpose(0, 1)
            elif tensor.ndim != 2:
                tensor = tensor.reshape(1, -1)
            if not tensor.dtype.is_floating_point:
                tensor = tensor.float() / 32768.0
            else:
                tensor = tensor.float()
                if tensor.numel() and float(tensor.abs().max()) > 2.0:
                    tensor = tensor / 32768.0
            return tensor.clamp(-1, 1).contiguous(), int(sample_rate)

        def result_duration_seconds(result):
            tensor, sample_rate = result_to_waveform(result)
            return tensor.shape[-1] / sample_rate

        def stream_piece_to_waveform(piece):
            if isinstance(piece, tuple) and len(piece) == 2:
                return result_to_waveform(piece)
            tensor = torch.as_tensor(piece).detach().cpu()
            if tensor.ndim == 1:
                tensor = tensor.unsqueeze(0)
            elif tensor.ndim != 2:
                tensor = tensor.reshape(1, -1)
            tensor = tensor.float()
            if tensor.numel() and float(tensor.abs().max()) > 2.0:
                tensor = tensor / 32768.0
            return tensor.clamp(-1, 1).contiguous(), 22050

        def infer_once(
            factor: float,
            native_target_seconds: float | None = None,
            seed_offset: int = 0,
        ):
            tts.gr_progress = progress
            waveforms = []
            block_segment_records: list[list[dict]] = []
            sample_rate = None
            native_chunk_durations = (
                allocate_native_chunk_durations(plan, native_target_seconds)
                if native_target_seconds is not None
                else (None,) * len(plan.chunks)
            )
            with safe_gpt_acceleration(sampling_values, plan) as (disabled, guarded):
                for block_index, chunk in enumerate(plan.chunks):
                    latest_segment_records: list[dict] = []

                    def generate_with_limit(limit: int):
                        nonlocal latest_segment_records
                        latest_segment_records = []
                        return tts.infer(
                            spk_audio_prompt=prompt_audio,
                            text=chunk.text,
                            output_path=None,
                            lang=language,
                            emo_audio_prompt=emotion_audio if emotion_mode == 1 else None,
                            emo_alpha=float(emotion_weight),
                            emo_vector=emo_vector,
                            use_emo_text=emotion_mode == 3,
                            emo_text=(emotion_text or "").strip() or None,
                            use_random=bool(random_emotion),
                            verbose=verbose,
                            do_sample=bool(do_sample),
                            temperature=float(temperature),
                            top_p=float(top_p),
                            top_k=int(top_k) if int(top_k) > 0 else None,
                            num_beams=int(num_beams),
                            repetition_penalty=float(repetition_penalty),
                            length_penalty=float(length_penalty),
                            max_mel_tokens=int(max_mel_tokens),
                            max_text_tokens_per_segment=int(limit),
                            interval_silence=int(segment_silence_ms),
                            text_normalization=bool(text_normalization),
                            duration_factor=float(factor),
                            target_duration=native_chunk_durations[block_index],
                            seed=seed + int(seed_offset) + block_index,
                            diffusion_steps=diffusion_steps,
                            inference_cfg_rate=inference_cfg_rate,
                            cfm_temperature=cfm_temperature,
                            segment_collector=latest_segment_records,
                        )

                    block_token_count = len(
                        tts.tokenizer.encode(
                            f"<|{str(language).lower()}|> {chunk.text}",
                            allowed_special="all",
                        )
                    )
                    inference_result, guard_report = run_with_long_text_guard(
                        generate_with_limit,
                        result_duration_seconds,
                        text=chunk.text,
                        language=language,
                        token_count=block_token_count,
                        max_tokens=plan.max_tokens,
                        duration_factor=factor,
                        check_duration=native_chunk_durations[block_index] is None,
                    )
                    guard_report.update(
                        speech_block=block_index + 1,
                        seed_offset=int(seed_offset),
                    )
                    long_text_guard_reports.append(guard_report)
                    waveform, block_rate = result_to_waveform(inference_result)
                    if sample_rate is None:
                        sample_rate = block_rate
                    elif sample_rate != block_rate:
                        raise RuntimeError("停顿语音块的采样率不一致。")
                    waveforms.append(waveform)
                    normalized_records: list[dict] = []
                    for raw_record in latest_segment_records:
                        record_rate = int(raw_record.get("sample_rate") or block_rate)
                        if record_rate != block_rate:
                            raise RuntimeError("内部文本分段的采样率不一致。")
                        record_waveform = torch.as_tensor(
                            raw_record.get("waveform")
                        ).detach().cpu()
                        if record_waveform.ndim == 1:
                            record_waveform = record_waveform.unsqueeze(0)
                        elif record_waveform.ndim != 2:
                            record_waveform = record_waveform.reshape(1, -1)
                        record_waveform = record_waveform.float()
                        if (
                            record_waveform.numel()
                            and float(record_waveform.abs().max()) > 2.0
                        ):
                            record_waveform = record_waveform / 32768.0
                        normalized_records.append(
                            {
                                **raw_record,
                                "index": len(
                                    [
                                        item
                                        for records in block_segment_records
                                        for item in records
                                    ]
                                )
                                + len(normalized_records)
                                + 1,
                                "speech_block": block_index + 1,
                                "language": language,
                                "sample_rate": block_rate,
                                "duration_seconds": (
                                    record_waveform.shape[-1] / block_rate
                                ),
                                "waveform": record_waveform.clamp(-1, 1).contiguous(),
                                "original_waveform": record_waveform.clamp(-1, 1).contiguous().clone(),
                                "selected_source": "original",
                            }
                        )
                    if not normalized_records:
                        normalized_records.append(
                            {
                                "index": sum(len(item) for item in block_segment_records)
                                + 1,
                                "speech_block": block_index + 1,
                                "text": chunk.text,
                                "language": language,
                                "sample_rate": block_rate,
                                "duration_seconds": waveform.shape[-1] / block_rate,
                                "waveform": waveform,
                                "original_waveform": waveform.clone(),
                                "selected_source": "original",
                            }
                        )
                    block_segment_records.append(normalized_records)

                flat_records = [
                    record for records in block_segment_records for record in records
                ]
                rate_reports = assess_segment_speech_rates(flat_records)
                if native_target_seconds is None and len(flat_records) >= 3:
                    retry_limit = max(
                        20,
                        min(
                            max(20, int(plan.max_tokens) - 1),
                            int(round(int(plan.max_tokens) * 2 / 3)),
                        ),
                    )
                    for rate_report in rate_reports:
                        if not rate_report.get("suspect"):
                            continue
                        rate_report["retried"] = False
                        if not bool(do_sample):
                            rate_report["retry_skipped"] = "deterministic_sampling"
                            continue
                        position = int(rate_report["position"])
                        record = flat_records[position]
                        try:
                            retry_result = tts.infer(
                                spk_audio_prompt=prompt_audio,
                                text=str(record["text"]),
                                output_path=None,
                                lang=language,
                                emo_audio_prompt=(
                                    emotion_audio if emotion_mode == 1 else None
                                ),
                                emo_alpha=float(emotion_weight),
                                emo_vector=emo_vector,
                                use_emo_text=emotion_mode == 3,
                                emo_text=(emotion_text or "").strip() or None,
                                use_random=bool(random_emotion),
                                verbose=verbose,
                                do_sample=True,
                                temperature=float(temperature),
                                top_p=float(top_p),
                                top_k=int(top_k) if int(top_k) > 0 else None,
                                num_beams=int(num_beams),
                                repetition_penalty=float(repetition_penalty),
                                length_penalty=float(length_penalty),
                                max_mel_tokens=int(max_mel_tokens),
                                max_text_tokens_per_segment=retry_limit,
                                interval_silence=int(segment_silence_ms),
                                text_normalization=False,
                                duration_factor=float(factor),
                                seed=(
                                    seed
                                    + int(seed_offset)
                                    + 100_003
                                    + position
                                ),
                                diffusion_steps=diffusion_steps,
                                inference_cfg_rate=inference_cfg_rate,
                                cfm_temperature=cfm_temperature,
                            )
                            retry_waveform, retry_rate = result_to_waveform(retry_result)
                            if retry_rate != sample_rate:
                                raise RuntimeError("语速异常段重试采样率不一致。")
                            retry_units_per_second = (
                                float(rate_report["speech_units"])
                                / max(
                                    1e-6,
                                    retry_waveform.shape[-1] / retry_rate,
                                )
                            )
                            accepted = retry_candidate_improves_rate(
                                float(rate_report["units_per_second"]),
                                retry_units_per_second,
                                float(rate_report["baseline_units_per_second"]),
                            )
                            rate_report.update(
                                retried=True,
                                retry_limit=retry_limit,
                                retry_duration_seconds=round(
                                    retry_waveform.shape[-1] / retry_rate, 4
                                ),
                                retry_units_per_second=round(
                                    retry_units_per_second, 4
                                ),
                                accepted=accepted,
                            )
                            record["retry_waveform"] = retry_waveform
                            if accepted:
                                record["waveform"] = retry_waveform
                                record["duration_seconds"] = (
                                    retry_waveform.shape[-1] / retry_rate
                                )
                                record["selected_source"] = "auto_retry"
                        except Exception as retry_error:
                            rate_report.update(
                                retried=True,
                                accepted=False,
                                retry_error=(
                                    str(retry_error).strip()
                                    or type(retry_error).__name__
                                ),
                            )
                    if any(item.get("accepted") for item in rate_reports):
                        silence_samples = round(
                            sample_rate * int(segment_silence_ms) / 1000
                        )
                        for block_index, records in enumerate(block_segment_records):
                            rebuilt: list[torch.Tensor] = []
                            for record_index, record in enumerate(records):
                                rebuilt.append(record["waveform"])
                                if (
                                    record_index < len(records) - 1
                                    and silence_samples > 0
                                ):
                                    rebuilt.append(
                                        torch.zeros(
                                            (record["waveform"].shape[0], silence_samples),
                                            dtype=record["waveform"].dtype,
                                        )
                                    )
                            waveforms[block_index] = torch.cat(rebuilt, dim=-1)
                for rate_report in rate_reports:
                    rate_report["seed_offset"] = int(seed_offset)
                segment_rate_guard_reports.extend(rate_reports)
            assert sample_rate is not None
            combined = concatenate_with_pauses(
                waveforms,
                sample_rate,
                [chunk.pause_after_ms for chunk in plan.chunks],
                plan.chunks[0].pause_before_ms,
            )
            return combined, sample_rate, disabled, guarded, {
                "block_records": block_segment_records,
                "rate_reports": rate_reports,
            }

        def stream_infer_once(factor: float, native_target_seconds: float | None = None):
            """Yield playable chunks and return the same final tensor as non-streaming inference."""
            tts.gr_progress = progress
            block_waveforms = []
            sample_rate = 22050
            native_chunk_durations = (
                allocate_native_chunk_durations(plan, native_target_seconds)
                if native_target_seconds is not None
                else (None,) * len(plan.chunks)
            )
            with safe_gpt_acceleration(sampling_values, plan) as (disabled, guarded):
                leading_ms = plan.chunks[0].pause_before_ms
                if leading_ms:
                    leading = torch.zeros(1, round(sample_rate * leading_ms / 1000))
                    yield leading, f"正在播放前置停顿 {leading_ms}ms"
                for block_index, chunk in enumerate(plan.chunks):
                    stream = tts.infer(
                        spk_audio_prompt=prompt_audio,
                        text=chunk.text,
                        output_path=None,
                        lang=language,
                        emo_audio_prompt=emotion_audio if emotion_mode == 1 else None,
                        emo_alpha=float(emotion_weight),
                        emo_vector=emo_vector,
                        use_emo_text=emotion_mode == 3,
                        emo_text=(emotion_text or "").strip() or None,
                        use_random=bool(random_emotion),
                        verbose=verbose,
                        do_sample=bool(do_sample),
                        temperature=float(temperature),
                        top_p=float(top_p),
                        top_k=int(top_k) if int(top_k) > 0 else None,
                        num_beams=int(num_beams),
                        repetition_penalty=float(repetition_penalty),
                        length_penalty=float(length_penalty),
                        max_mel_tokens=int(max_mel_tokens),
                        max_text_tokens_per_segment=int(plan.max_tokens),
                        interval_silence=int(segment_silence_ms),
                        text_normalization=bool(text_normalization),
                        duration_factor=float(factor),
                        target_duration=native_chunk_durations[block_index],
                        seed=seed + block_index,
                        diffusion_steps=diffusion_steps,
                        inference_cfg_rate=inference_cfg_rate,
                        cfm_temperature=cfm_temperature,
                        stream_return=True,
                    )
                    pieces = []
                    for piece_index, piece in enumerate(stream, 1):
                        waveform_piece, piece_rate = stream_piece_to_waveform(piece)
                        if piece_rate != sample_rate:
                            raise RuntimeError("流式音频块的采样率不一致。")
                        pieces.append(waveform_piece)
                        yield waveform_piece, (
                            f"正在流式生成语音块 {block_index + 1}/{len(plan.chunks)}，"
                            f"已返回 {piece_index} 个音频片段"
                        )
                    if not pieces:
                        raise RuntimeError("IndexTTS 没有返回流式音频片段。")
                    block_waveforms.append(torch.cat(pieces, dim=-1))
                    pause_ms = chunk.pause_after_ms
                    if pause_ms:
                        pause = torch.zeros(1, round(sample_rate * pause_ms / 1000))
                        yield pause, f"正在播放语音块后的停顿 {pause_ms}ms"
            combined = concatenate_with_pauses(
                block_waveforms,
                sample_rate,
                [chunk.pause_after_ms for chunk in plan.chunks],
                plan.chunks[0].pause_before_ms,
            )
            return combined, sample_rate, disabled, guarded

        # Gradio registers streaming output state only after the streaming Audio
        # component receives a non-update value. If a generator returns gr.skip()
        # before emitting its first chunk, Gradio 5.45 later raises KeyError for
        # that component while ending the stream (the UI reported "Error 181").
        stream_output_started = False
        try:
            native_requested = target_duration_mode == "native" and target_duration_seconds > 0
            long_latin_guard_required = (
                str(language).upper() in {"EN", "ES"}
                and any(int(segment["token_count"]) >= 32 for segment in plan.segments)
            )
            segment_rate_guard_required = (
                not native_requested
                and bool(do_sample)
                and len(plan.segments) >= 3
            )
            stream_effective = (
                bool(stream_preview)
                and target_duration_mode in {"off", "native"}
                and retry_count == 0
                and not long_latin_guard_required
                and not segment_rate_guard_required
            )
            stream_note = ""
            if bool(stream_preview) and not stream_effective:
                if segment_rate_guard_required:
                    stream_note = (
                        "多段文本已自动切换为完整生成，以执行跨段语速检查和异常段自动重试；"
                        "流式试听未启用，不影响最终音频输出。"
                    )
                elif long_latin_guard_required:
                    stream_note = (
                        "长英文/西语需要在返回前完成异常检测和自动缩短分段重试；"
                        "本次自动关闭流式试听，仅输出校验后的最终音频。"
                    )
                else:
                    stream_note = (
                        "ASR 自动质检或所选兼容目标时长模式需要完成全部候选后再播放；"
                        "本次仅输出最终音频。"
                    )
            if stream_effective:
                stream_generator = stream_infer_once(
                    duration_factor,
                    target_duration_seconds if native_requested else None,
                )
                try:
                    while True:
                        try:
                            preview_waveform, preview_status = next(stream_generator)
                        except StopIteration as finished:
                            waveform, sample_rate, accel_disabled, cache_risk_guarded = finished.value
                            selected_segment_session = None
                            runtime_note = ""
                            break
                        stream_output_started = True
                        yield (
                            (sample_rate if 'sample_rate' in locals() else 22050, preview_waveform.squeeze(0).numpy()),
                            gr.skip(),
                            gr.skip(),
                            gr.skip(),
                            format_pronunciation_report(pronunciation_result) + "\n\n" + preview_status,
                            "正在生成；完成后显示真实耗时、RTF 与 CUDA 峰值显存。",
                            gr.skip(),
                            gr.skip(),
                            gr.skip(),
                            gr.skip(),
                        )
                except Exception as stream_error:
                    (
                        waveform,
                        sample_rate,
                        accel_disabled,
                        cache_risk_guarded,
                        selected_segment_session,
                    ), runtime_note = execute_with_runtime_fallback(
                        lambda: infer_once(
                            duration_factor,
                            target_duration_seconds if native_requested else None,
                        ),
                        initial_error=stream_error,
                    )
            else:
                (
                    waveform,
                    sample_rate,
                    accel_disabled,
                    cache_risk_guarded,
                    selected_segment_session,
                ), runtime_note = execute_with_runtime_fallback(
                    lambda: infer_once(
                        duration_factor,
                        target_duration_seconds if native_requested else None,
                    )
                )
            used_factor = duration_factor
            duration_report = {"mode": "off", "action": "unchanged"}
            if native_requested:
                waveform, duration_report = apply_duration_policy(
                    waveform, sample_rate, target_duration_seconds, "exact"
                )
                duration_report["mode"] = "native"
                duration_report["engine"] = "length_regulator"
            elif target_duration_mode != "off" and target_duration_seconds > 0:
                actual_ms = waveform.shape[-1] * 1000 / sample_rate
                fitted = fit_duration_factor(
                    used_factor, actual_ms, target_duration_seconds * 1000
                )
                if abs(fitted - used_factor) >= 0.02:
                    (
                        waveform,
                        sample_rate,
                        disabled_again,
                        guarded_again,
                        selected_segment_session,
                    ), second_note = execute_with_runtime_fallback(
                        lambda: infer_once(fitted)
                    )
                    accel_disabled = accel_disabled or disabled_again
                    cache_risk_guarded = cache_risk_guarded or guarded_again
                    runtime_note = "；".join(item for item in (runtime_note, second_note) if item)
                    used_factor = fitted
                if target_duration_mode in {"pad", "exact"}:
                    waveform, duration_report = apply_duration_policy(
                        waveform, sample_rate, target_duration_seconds, target_duration_mode
                    )
                else:
                    duration_report = {
                        "mode": "natural",
                        "target_ms": round(target_duration_seconds * 1000),
                        "final_ms": round(waveform.shape[-1] * 1000 / sample_rate),
                        "used_duration_factor": round(used_factor, 4),
                        "action": "regenerated" if used_factor != duration_factor else "unchanged",
                    }
            waveform, postprocess_report = postprocess_waveform(
                waveform,
                sample_rate,
                str(postprocess_preset),
                float(postprocess_strength),
            )
            quality_report = {"enabled": False, "additional_candidates": 0}
            candidate_paths: list[str] = []
            if retry_count:
                quality_asr_enabled = asr_available(
                    str(quality_asr_backend),
                    download_root=data_dir / "asr_models",
                    language=str(language),
                )
                candidate_dir = data_dir / "quality_candidates" / target.stem
                candidate_dir.mkdir(parents=True, exist_ok=True)

                def review_candidate(candidate, candidate_rate, attempt_index):
                    candidate_path = candidate_dir / f"candidate_{attempt_index + 1:02d}_seed_{seed + attempt_index}.wav"
                    save_audio_file(candidate_path, candidate, candidate_rate)
                    candidate_paths.append(str(candidate_path))
                    technical = technical_audio_review(candidate, candidate_rate)
                    result = {
                        "expected_text": text,
                        "recognized_text": "",
                        "passed": False,
                        "similarity": None,
                        "technical": technical,
                        "attempt": attempt_index + 1,
                        "seed": seed + attempt_index,
                    }
                    if quality_asr_enabled:
                        try:
                            transcript = transcribe_audio_file(
                                candidate_path,
                                language=language,
                                backend=str(quality_asr_backend),
                                model_name=str(quality_asr_model),
                                device=str(quality_asr_device),
                                download_root=data_dir / "asr_models",
                            )
                            result.update(transcript)
                            result.update(review_transcript(
                                text,
                                transcript["text"],
                                language,
                                float(quality_threshold),
                            ))
                        except Exception as exc:
                            result["error"] = str(exc).strip() or type(exc).__name__
                    result["combined_score"] = combined_candidate_score(
                        technical["score"], result.get("similarity")
                    )
                    return result

                candidates = [(waveform, sample_rate)]
                candidate_segment_sessions = [selected_segment_session]
                attempts = [review_candidate(waveform, sample_rate, 0)]
                for retry_index in range(1, retry_count + 1):
                    (
                        candidate,
                        candidate_rate,
                        disabled_again,
                        guarded_again,
                        candidate_segment_session,
                    ), retry_note = (
                        execute_with_runtime_fallback(
                            lambda retry_index=retry_index: infer_once(
                                used_factor,
                                target_duration_seconds if native_requested else None,
                                retry_index,
                            )
                        )
                    )
                    accel_disabled = accel_disabled or disabled_again
                    cache_risk_guarded = cache_risk_guarded or guarded_again
                    runtime_note = "；".join(
                        item for item in (runtime_note, retry_note) if item
                    )
                    if native_requested:
                        candidate, _candidate_duration = apply_duration_policy(
                            candidate,
                            candidate_rate,
                            target_duration_seconds,
                            "exact",
                        )
                    elif target_duration_mode in {"pad", "exact"}:
                        candidate, _candidate_duration = apply_duration_policy(
                            candidate,
                            candidate_rate,
                            target_duration_seconds,
                            target_duration_mode,
                        )
                    candidate, _candidate_post = postprocess_waveform(
                        candidate,
                        candidate_rate,
                        str(postprocess_preset),
                        float(postprocess_strength),
                    )
                    candidate_review = review_candidate(
                        candidate,
                        candidate_rate,
                        retry_index,
                    )
                    candidates.append((candidate, candidate_rate))
                    candidate_segment_sessions.append(candidate_segment_session)
                    attempts.append(candidate_review)
                selected_index = select_best_candidate(attempts)
                waveform, sample_rate = candidates[selected_index]
                selected_segment_session = candidate_segment_sessions[selected_index]
                selected_review = attempts[selected_index]
                quality_report = {
                    "enabled": quality_asr_enabled,
                    "selection_method": "asr+technical" if quality_asr_enabled else "technical",
                    "additional_candidates": retry_count,
                    "attempt_count": len(attempts),
                    "selected_candidate": selected_index + 1,
                    "selected_seed": selected_review["seed"],
                    "passed": bool(selected_review["passed"]),
                    "similarity": selected_review.get("similarity"),
                    "recognized_text": selected_review.get("recognized_text", selected_review.get("text", "")),
                    "attempts": attempts,
                }
            save_audio_file(target, waveform, sample_rate)
            if selected_segment_session and selected_segment_session.get("block_records"):
                workspace = data_dir / "segment_rate_workspaces" / target.stem
                block_records = selected_segment_session["block_records"]
                block_pauses = []
                for block_index, records in enumerate(block_records):
                    chunk = plan.chunks[block_index]
                    block_pauses.append(
                        {
                            "index": block_index + 1,
                            "segment_indices": [int(record["index"]) for record in records],
                            "pause_before_ms": int(chunk.pause_before_ms),
                            "pause_after_ms": int(chunk.pause_after_ms),
                        }
                    )
                session_reports = list(selected_segment_session.get("rate_reports") or [])
                session_seed_offset = int(
                    session_reports[0].get("seed_offset") or 0
                ) if session_reports else 0

                def save_segment_audio(path, audio, rate):
                    tensor = torch.as_tensor(audio).detach().cpu().float()
                    if tensor.ndim == 1:
                        tensor = tensor.unsqueeze(0)
                    elif tensor.ndim != 2:
                        tensor = tensor.reshape(1, -1)
                    save_audio_file(path, tensor.clamp(-1, 1), int(rate))

                segment_manifest_path = write_segment_workspace(
                    workspace,
                    block_records=block_records,
                    reports=session_reports,
                    block_pauses=block_pauses,
                    settings={
                        "prompt_audio": str(prompt_audio),
                        "language": str(language),
                        "emotion_mode": int(emotion_mode),
                        "emotion_audio": str(emotion_audio or ""),
                        "emotion_alpha": float(emotion_weight),
                        "emotion_vector": (
                            [float(item) for item in emo_vector]
                            if emo_vector is not None
                            else None
                        ),
                        "emotion_text": str((emotion_text or "").strip()),
                        "random_emotion": bool(random_emotion),
                        "do_sample": bool(do_sample),
                        "temperature": float(temperature),
                        "top_p": float(top_p),
                        "top_k": int(top_k),
                        "num_beams": int(num_beams),
                        "repetition_penalty": float(repetition_penalty),
                        "length_penalty": float(length_penalty),
                        "max_mel_tokens": int(max_mel_tokens),
                        "max_text_tokens": int(max_text_tokens),
                        "segment_silence_ms": int(segment_silence_ms),
                        "duration_factor": float(used_factor),
                        "target_duration_mode": str(target_duration_mode),
                        "target_duration_seconds": float(target_duration_seconds),
                        "postprocess_preset": str(postprocess_preset),
                        "postprocess_strength": float(postprocess_strength),
                        "seed": int(seed),
                        "seed_offset": session_seed_offset,
                        "diffusion_steps": int(diffusion_steps),
                        "inference_cfg_rate": float(inference_cfg_rate),
                        "cfm_temperature": float(cfm_temperature),
                    },
                    output_path=target,
                    save_audio=save_segment_audio,
                )
        except Exception as exc:
            traceback.print_exc()
            detail = str(exc).strip() or type(exc).__name__
            raise gr.Error(f"语音生成失败：{detail}") from exc
        if not target.exists():
            raise gr.Error("语音生成失败，请查看桌面启动日志。")

        waveform, sample_rate = load_audio_file(target)
        audio_duration = waveform.shape[-1] / sample_rate
        performance = finish_runtime_measurement(
            performance_measurement,
            audio_duration,
        )
        metrics = format_runtime_metrics(performance)
        if accel_disabled and not cache_risk_guarded:
            metrics += "；当前采样参数与 GPT 加速不兼容，本次已使用普通 GPT 路径"
        if cache_risk_guarded:
            metrics += "；GPT 合成提示 KV Cache 保护已触发"
        metrics += (
            f"；分段 {len(plan.segments)}（上限 {plan.max_tokens} Token），"
            f"外加停顿 {plan.total_pause_ms}ms；目标时长={json.dumps(duration_report, ensure_ascii=False)}；"
            f"CFM={diffusion_steps}步/CFG {inference_cfg_rate:.2f}/温度 {cfm_temperature:.2f}/seed {seed}；"
            f"后处理={json.dumps(postprocess_report, ensure_ascii=False)}"
        )
        metrics += f"；ASR自动质检={json.dumps(quality_report, ensure_ascii=False)}"
        latin_guard_reports = [
            item for item in long_text_guard_reports if item.get("enabled")
        ]
        if latin_guard_reports:
            metrics += "；长英文/西语保护=" + json.dumps(
                latin_guard_reports, ensure_ascii=False
            )
        selected_rate_reports = (
            list(selected_segment_session.get("rate_reports") or [])
            if selected_segment_session
            else segment_rate_guard_reports
        )
        rate_guard_reports = [
            item
            for item in selected_rate_reports
            if item.get("eligible") or item.get("suspect")
        ]
        if rate_guard_reports:
            metrics += "；跨段语速保护=" + json.dumps(
                rate_guard_reports, ensure_ascii=False
            )
        if runtime_note:
            metrics += "；" + runtime_note
        if stream_note:
            metrics += "；" + stream_note

        history_warning = append_history_best_effort(output_dir, {
            "schema_version": 2,
            "id": uuid.uuid4().hex,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": "single",
            "title": _history_excerpt(text),
            "language": language,
            "duration_factor": duration_factor,
            "emotion_mode": EMOTION_MODES[emotion_mode],
            "text": text,
            "resolved_text": resolved_text,
            "file": str(target),
            "attachments": {"audio": str(target)},
            "metrics": metrics,
            "performance": performance,
            "segment_rate_guard": rate_guard_reports,
            "segment_workspace": str(segment_manifest_path or ""),
        })
        if history_warning:
            metrics += "；" + history_warning
        try:
            memory_report = apply_memory_policy()
            metrics += "；模型生命周期=" + json.dumps(memory_report, ensure_ascii=False)
        except Exception as exc:  # Cleanup failure must not hide an already saved WAV.
            traceback.print_exc()
            metrics += f"；模型清理失败（音频仍可下载）：{str(exc).strip() or type(exc).__name__}"
        final_stream_output = (
            gr.skip()
            if stream_output_started
            else None
        )
        yield (
            final_stream_output,
            str(target),
            candidate_paths,
            load_history_best_effort(output_dir),
            format_pronunciation_report(pronunciation_result) + "\n\n" + metrics,
            metrics,
            segment_rate_rows(selected_rate_reports),
            render_segment_rate_html(selected_rate_reports),
            gr.update(
                choices=(
                    segment_choices(load_segment_workspace(segment_manifest_path))
                    if segment_manifest_path
                    else []
                ),
                value=(
                    next(
                        (
                            str(item.get("index"))
                            for item in selected_rate_reports
                            if item.get("suspect")
                        ),
                        str(selected_rate_reports[0].get("index"))
                        if selected_rate_reports
                        else None,
                    )
                ),
            ),
            str(segment_manifest_path or ""),
        )

    def load_segment_artifacts_event(manifest_path, segment_index):
        if not manifest_path or not segment_index:
            return None, None, None, "尚无可审计的内部文本分段。"
        try:
            manifest = load_segment_workspace(manifest_path)
            artifacts = selected_segment_artifacts(manifest, segment_index)
        except Exception as exc:
            return None, None, None, f"读取分段试听文件失败：{exc}"
        segment = artifacts["segment"]
        report = segment.get("report") or {}
        status = (
            f"第 {segment['index']} 段｜原始 {float(report.get('units_per_second') or 0):.3f} 单位/秒｜"
            f"基线 {float(report.get('baseline_units_per_second') or 0):.3f}｜"
            f"当前采用：{segment.get('selected_source', 'original')}。"
        )
        if not artifacts["retry_audio"]:
            status += " 该段没有触发自动重试；仍可手动单独重做。"
        return (
            artifacts["original_audio"],
            artifacts["retry_audio"],
            artifacts["selected_audio"],
            status,
        )

    def redo_internal_segment_event(
        manifest_path,
        segment_index,
        progress=gr.Progress(),
    ):
        ensure_model()
        if not manifest_path or not segment_index:
            raise gr.Error("请先生成多段长文本并选择一个内部段。")
        try:
            manifest = load_segment_workspace(manifest_path)
            artifacts = selected_segment_artifacts(manifest, segment_index)
            segment = artifacts["segment"]
            settings = manifest.get("settings") or {}
            index = int(segment["index"])
            redo_count = int(segment.get("redo_count") or 0) + 1
            progress(0.05, desc=f"单独重做第 {index} 个内部文本段")
            vector = settings.get("emotion_vector")
            retry_seed = (
                int(settings.get("seed") or 0)
                + int(settings.get("seed_offset") or 0)
                + 200_003
                + index * 997
                + redo_count * 100_003
            ) & 0xFFFFFFFF
            generated = tts.infer(
                spk_audio_prompt=str(settings["prompt_audio"]),
                text=str(segment["text"]),
                output_path=None,
                lang=str(segment.get("language") or settings.get("language") or "ZH"),
                emo_audio_prompt=(
                    str(settings.get("emotion_audio"))
                    if int(settings.get("emotion_mode") or 0) == 1
                    and settings.get("emotion_audio")
                    else None
                ),
                emo_alpha=float(settings.get("emotion_alpha") or 1.0),
                emo_vector=vector,
                use_emo_text=int(settings.get("emotion_mode") or 0) == 3,
                emo_text=str(settings.get("emotion_text") or "") or None,
                use_random=bool(settings.get("random_emotion")),
                do_sample=True,
                temperature=float(settings.get("temperature") or 0.8),
                top_p=float(settings.get("top_p") or 0.8),
                top_k=(
                    int(settings.get("top_k"))
                    if int(settings.get("top_k") or 0) > 0
                    else None
                ),
                num_beams=int(settings.get("num_beams") or 3),
                repetition_penalty=float(settings.get("repetition_penalty") or 10.0),
                length_penalty=float(settings.get("length_penalty") or 0.0),
                max_mel_tokens=int(settings.get("max_mel_tokens") or 1500),
                max_text_tokens_per_segment=max(
                    20,
                    int(round(int(settings.get("max_text_tokens") or 120) * 2 / 3)),
                ),
                interval_silence=int(settings.get("segment_silence_ms") or 0),
                text_normalization=False,
                duration_factor=float(settings.get("duration_factor") or 1.0),
                seed=retry_seed,
                diffusion_steps=int(settings.get("diffusion_steps") or 25),
                inference_cfg_rate=float(settings.get("inference_cfg_rate") or 0.7),
                cfm_temperature=float(settings.get("cfm_temperature") or 1.0),
            )
            if isinstance(generated, tuple) and len(generated) == 2:
                result = generated
            else:
                result = None
                for result in generated:
                    pass
            if not isinstance(result, tuple) or len(result) != 2:
                raise RuntimeError("IndexTTS 没有返回可用的单段音频。")
            retry_rate, raw = result
            retry_waveform = torch.as_tensor(raw).detach().cpu()
            if retry_waveform.ndim == 1:
                retry_waveform = retry_waveform.unsqueeze(0)
            elif retry_waveform.ndim == 2 and retry_waveform.shape[-1] == 1:
                retry_waveform = retry_waveform.transpose(0, 1)
            elif retry_waveform.ndim != 2:
                retry_waveform = retry_waveform.reshape(1, -1)
            retry_waveform = retry_waveform.float()
            if retry_waveform.numel() and float(retry_waveform.abs().max()) > 2.0:
                retry_waveform = retry_waveform / 32768.0
            retry_waveform = retry_waveform.clamp(-1, 1).contiguous()
            if int(retry_rate) != int(segment.get("sample_rate") or retry_rate):
                raise RuntimeError("单段重做结果的采样率与原任务不一致。")
            workspace = Path(manifest["workspace"])
            retry_path = workspace / f"segment_{index:03d}_manual_retry_{redo_count:02d}.wav"
            save_audio_file(retry_path, retry_waveform, int(retry_rate))
            units = float((segment.get("report") or {}).get("speech_units") or 0.0)
            duration = retry_waveform.shape[-1] / int(retry_rate)
            retry_units_per_second = units / duration if units > 0 and duration > 0 else 0.0
            manifest = select_replacement_audio(
                manifest_path,
                index,
                retry_path,
                source="manual_retry",
                report_update={
                    "manual_retried": True,
                    "manual_retry_seed": retry_seed,
                    "manual_retry_duration_seconds": round(duration, 4),
                    "manual_retry_units_per_second": round(retry_units_per_second, 4),
                },
            )
            progress(0.72, desc="重新合并全部内部段")
            rebuilt, sample_rate = compose_segment_workspace(
                manifest,
                lambda path: load_audio_file(path),
            )
            target_mode = str(settings.get("target_duration_mode") or "off")
            target_seconds = float(settings.get("target_duration_seconds") or 0.0)
            if target_mode in {"pad", "exact"} and target_seconds > 0:
                rebuilt, _duration_report = apply_duration_policy(
                    rebuilt, sample_rate, target_seconds, target_mode
                )
            rebuilt, _postprocess = postprocess_waveform(
                rebuilt,
                sample_rate,
                str(settings.get("postprocess_preset") or "off"),
                float(settings.get("postprocess_strength") or 1.0),
            )
            output_path = Path(manifest["output_path"])
            backup = workspace / "final_before_manual_segment_redo.wav"
            if output_path.is_file() and not backup.exists():
                shutil.copy2(output_path, backup)
            save_audio_file(output_path, rebuilt, sample_rate)
            refreshed = load_segment_workspace(manifest_path)
            reports = [
                dict(item.get("report") or {}) for item in refreshed.get("segments", [])
            ]
            updated_artifacts = selected_segment_artifacts(refreshed, index)
            progress(1.0, desc="单段重做并合并完成")
            return (
                str(output_path),
                segment_rate_rows(reports),
                render_segment_rate_html(reports),
                gr.update(choices=segment_choices(refreshed), value=str(index)),
                updated_artifacts["original_audio"],
                updated_artifacts["retry_audio"],
                updated_artifacts["selected_audio"],
                (
                    f"第 {index} 段已使用 seed {retry_seed} 单独重做并合入最终音频；"
                    f"新段 {duration:.3f} 秒 / {retry_units_per_second:.3f} 单位每秒。"
                    "首次重做前的完整音频已保存在分段工作区，可随时恢复。"
                ),
            )
        except Exception as exc:
            traceback.print_exc()
            raise gr.Error(f"内部单段重做失败：{str(exc).strip() or type(exc).__name__}") from exc

    def save_preset_event(
        name,
        prompt_audio_value,
        text_value,
        language_value,
        duration_value,
        emotion_mode_value,
        emotion_audio_value,
        emotion_weight_value,
        emotion_text_value,
        random_emotion_value,
        pronunciation_strict_value,
        *values,
    ):
        vector_values = [float(value) for value in values[:8]]
        (
            do_sample_value,
            temperature_value,
            top_p_value,
            top_k_value,
            num_beams_value,
            repetition_penalty_value,
            length_penalty_value,
            max_mel_tokens_value,
            seed_value,
            diffusion_steps_value,
            inference_cfg_rate_value,
            cfm_temperature_value,
            stream_preview_value,
            segmentation_mode_value,
            max_text_tokens_value,
            segment_silence_value,
            pause_preset_value,
            comma_pause_value,
            sentence_pause_value,
            paragraph_pause_value,
            text_normalization_value,
            target_duration_mode_value,
            target_duration_seconds_value,
            postprocess_preset_value,
            postprocess_strength_value,
        ) = values[8:]
        settings = {
            "text": str(text_value or ""),
            "language": str(language_value or "ZH"),
            "duration_factor": float(duration_value),
            "emotion_mode": normalize_emotion_mode_index(emotion_mode_value),
            "emotion_weight": float(emotion_weight_value),
            "emotion_text": str(emotion_text_value or ""),
            "random_emotion": bool(random_emotion_value),
            "emotion_vector": vector_values,
            "pronunciation_strict": bool(pronunciation_strict_value),
            "advanced": {
                "do_sample": bool(do_sample_value),
                "temperature": float(temperature_value),
                "top_p": float(top_p_value),
                "top_k": int(top_k_value),
                "num_beams": int(num_beams_value),
                "repetition_penalty": float(repetition_penalty_value),
                "length_penalty": float(length_penalty_value),
                "max_mel_tokens": int(max_mel_tokens_value),
                "seed": int(seed_value),
                "diffusion_steps": int(diffusion_steps_value),
                "inference_cfg_rate": float(inference_cfg_rate_value),
                "cfm_temperature": float(cfm_temperature_value),
                "stream_preview": bool(stream_preview_value),
                "segmentation_mode": str(segmentation_mode_value),
                "max_text_tokens": int(max_text_tokens_value),
                "segment_silence_ms": int(segment_silence_value),
                "pause_preset": str(pause_preset_value),
                "comma_pause_ms": int(comma_pause_value),
                "sentence_pause_ms": int(sentence_pause_value),
                "paragraph_pause_ms": int(paragraph_pause_value),
                "text_normalization": bool(text_normalization_value),
                "target_duration_mode": str(target_duration_mode_value),
                "target_duration_seconds": float(target_duration_seconds_value),
                "postprocess_preset": str(postprocess_preset_value),
                "postprocess_strength": float(postprocess_strength_value),
            },
        }
        try:
            save_preset(
                data_dir,
                name,
                settings,
                prompt_audio=prompt_audio_value,
                emotion_audio=emotion_audio_value,
            )
        except Exception as exc:
            raise gr.Error(f"预设保存失败：{exc}") from exc
        choices = [""] + list_presets(data_dir)
        return gr.update(choices=choices, value=str(name).strip()), f"已保存预设：{str(name).strip()}"

    def load_preset_event(name):
        preset = load_preset(data_dir, name)
        if not preset:
            raise gr.Error("预设不存在或已损坏。")
        settings = preset.get("settings") or {}
        advanced = settings.get("advanced") or {}
        vector = list(settings.get("emotion_vector") or [0.0] * 8)[:8]
        vector.extend([0.0] * (8 - len(vector)))
        available_mode_count = len(EMOTION_MODES) if qwen_emotion_available else 3
        mode = normalize_emotion_mode_index(
            settings.get("emotion_mode", 0),
            available_mode_count,
        )
        warning = ""
        if (
            normalize_emotion_mode_index(settings.get("emotion_mode", 0)) == 3
            and not qwen_emotion_available
        ):
            warning = "；当前为低显存模式，情感描述文本已改为跟随音色参考"
        audio = preset.get("audio") or {}
        return (
            audio.get("prompt"),
            settings.get("text", ""),
            settings.get("language", "ZH"),
            settings.get("duration_factor", 1.0),
            emotion_mode_ui_value(mode, available_mode_count),
            audio.get("emotion"),
            settings.get("emotion_weight", 0.65),
            settings.get("emotion_text", ""),
            settings.get("random_emotion", False),
            *vector,
            settings.get("pronunciation_strict", True),
            advanced.get("do_sample", True),
            advanced.get("temperature", 0.8),
            advanced.get("top_p", 0.8),
            advanced.get("top_k", 30),
            advanced.get("num_beams", 3),
            advanced.get("repetition_penalty", 10.0),
            advanced.get("length_penalty", 0.0),
            advanced.get("max_mel_tokens", 1500),
            advanced.get("seed", 0),
            advanced.get("diffusion_steps", 25),
            advanced.get("inference_cfg_rate", 0.7),
            advanced.get("cfm_temperature", 1.0),
            advanced.get("stream_preview", True),
            advanced.get("segmentation_mode", "auto"),
            advanced.get("max_text_tokens", 120),
            advanced.get("segment_silence_ms", 200),
            advanced.get("pause_preset", "off"),
            advanced.get("comma_pause_ms", 100),
            advanced.get("sentence_pause_ms", 300),
            advanced.get("paragraph_pause_ms", 600),
            advanced.get("text_normalization", True),
            advanced.get("target_duration_mode", "off"),
            advanced.get("target_duration_seconds", 0.0),
            advanced.get("postprocess_preset", "off"),
            advanced.get("postprocess_strength", 1.0),
            f"已载入预设：{name}{warning}",
        )

    def delete_preset_event(name):
        if not name:
            raise gr.Error("请先选择要删除的预设。")
        if not delete_preset(data_dir, name):
            raise gr.Error("预设不存在。")
        return gr.update(choices=[""] + list_presets(data_dir), value=""), f"已删除预设：{name}"

    def voice_rows(query="", tags="", favorites_only=False):
        def emotion_summary(item: VoiceProfile) -> str:
            if item.emotion_mode == "speaker":
                return "跟随音色参考"
            if item.emotion_mode == "reference_audio":
                return "情感参考音频 · " + Path(item.emotion_audio_path).name
            if item.emotion_mode == "text":
                return "文本 · " + (item.emotion_text or "分析每句台词")
            populated = [
                f"{label}{value:.2f}"
                for label, value in zip(EMOTION_LABELS, item.emotion_vector)
                if value > 0
            ]
            suffix = " · 随机原型" if item.emotion_use_random else ""
            return "八维向量 · " + (" / ".join(populated) or "全零") + suffix

        rows = []
        for item in voice_library.search(
            str(query or ""), tags=str(tags or ""), favorites_only=bool(favorites_only)
        ):
            quality = item.quality or {}
            score = quality.get("score")
            quality_text = (
                f"{score}/100 · {quality.get('grade', '')}" if score is not None else "未检测"
            )
            rows.append(
                [
                    "★" if item.favorite else "",
                    item.name,
                    "、".join(item.tags),
                    item.language,
                    quality_text,
                    emotion_summary(item),
                    item.notes,
                    item.audio_path,
                ]
            )
        return rows

    def voice_choices():
        return [item.name for item in voice_library.list()]

    def filter_voice_library_event(query, tags, favorites_only):
        rows = voice_rows(query, tags, favorites_only)
        return rows, f"当前显示 {len(rows)} 个音色；搜索会匹配名称、标签和备注。"

    def load_single_voice_event(name):
        """Load a persisted voice into the regular single-generation audio input."""

        if not name:
            return gr.update(), (
                "未选择已保存音色；仍可在下方上传、拖入或录制参考音频。"
            )
        try:
            profile = voice_library.get(name)
        except KeyError as exc:
            raise gr.Error(f"载入已保存音色失败：{exc}") from exc
        return (
            profile.audio_path,
            f"已载入“{profile.name}”的音色参考，可直接生成。"
            "这里只复用音色音频，不会覆盖本页当前的语言、情感或生成参数。",
        )

    def refresh_single_voice_event(selected):
        choices = voice_choices()
        current = str(selected or "").strip()
        if current and current in choices:
            profile = voice_library.get(current)
            return (
                gr.update(choices=choices, value=current),
                profile.audio_path,
                f"音色库已刷新，共 {len(choices)} 个角色；已重新载入“{profile.name}”。",
            )
        if current:
            return (
                gr.update(choices=choices, value=None),
                None,
                f"音色库已刷新，共 {len(choices)} 个角色；原选择已不存在，请重新选择。",
            )
        return (
            gr.update(choices=choices, value=None),
            gr.update(),
            f"音色库已刷新，共 {len(choices)} 个角色。请选择一个角色，或继续上传参考音频。",
        )

    def save_voice_event(
        name,
        audio,
        voice_language,
        emotion_mode_value,
        emotion_audio_value,
        emotion_text_value,
        emotion_strength_value,
        emotion_random_value,
        *values,
    ):
        if len(values) >= 14:
            tags_value, favorite_value, notes_value = values[:3]
            vector_values = values[3:11]
            dictionary_text, selected_voice, update_selected = values[11:14]
        elif len(values) >= 11:  # Desktop 0.20 and older event/test compatibility.
            tags_value, favorite_value, notes_value = "", False, ""
            vector_values = values[:8]
            dictionary_text, selected_voice, update_selected = values[8:11]
        else:
            raise gr.Error("保存角色音色参数不完整，请刷新页面后重试。")
        if not audio:
            raise gr.Error("请上传角色的音色参考音频。")
        if update_selected and not selected_voice:
            raise gr.Error("要更新或改名，请先选择并载入已有角色。")
        emotion_mode_id = PROFILE_EMOTION_MODE_IDS[
            normalize_emotion_mode_index(emotion_mode_value)
        ]
        try:
            try:
                waveform, sample_rate = load_audio_file(audio)
                quality = analyze_reference_audio(waveform, int(sample_rate))
            except Exception:
                quality = {}
            profile = voice_library.save(
                name,
                audio,
                voice_language,
                emotion_mode=emotion_mode_id,
                emotion_text=str(emotion_text_value or "").strip(),
                emotion_strength=float(emotion_strength_value),
                emotion_audio=emotion_audio_value,
                emotion_vector=vector_values,
                emotion_use_random=bool(emotion_random_value),
                pronunciation_dictionary=str(dictionary_text or ""),
                tags=str(tags_value or ""),
                favorite=bool(favorite_value),
                notes=str(notes_value or ""),
                quality=quality,
                replace_name_or_id=selected_voice if update_selected else None,
                allow_name_overwrite=False,
            )
        except Exception as exc:
            raise gr.Error(f"保存角色音色失败：{exc}") from exc
        choices = voice_choices()
        return (
            voice_rows(),
            gr.update(choices=choices, value=profile.name),
            gr.update(choices=choices),
            gr.update(choices=choices, value=profile.name),
            profile.audio_path,
            f"已同步“{profile.name}”到语音生成页，可直接复用其音色参考。",
            False,
            (
                f"已保存角色音色：{profile.name}，音色库共 {len(choices)} 个角色。参考音频质量 "
                f"{profile.quality.get('score', '—')}/100（{profile.quality.get('grade', '未评级')}）。"
            ),
        )

    def load_voice_event(name):
        if not name:
            raise gr.Error("请先选择要载入的角色。")
        try:
            profile = voice_library.get(name)
        except KeyError as exc:
            raise gr.Error(str(exc)) from exc
        return (
            profile.name,
            profile.audio_path,
            profile.language,
            emotion_mode_ui_value(profile.emotion_mode),
            profile.emotion_audio_path or None,
            profile.emotion_text,
            profile.emotion_strength,
            profile.emotion_use_random,
            *profile.emotion_vector,
            profile.pronunciation_dictionary,
            "、".join(profile.tags),
            profile.favorite,
            profile.notes,
            False,
            f"已载入：{profile.name}。另存为新角色请填写不同名称；"
            "修改或改名当前角色，请主动勾选“更新所选角色”。",
        )

    def new_voice_event():
        return (
            "",
            None,
            "ZH",
            EMOTION_MODES[0],
            None,
            "",
            0.65,
            False,
            *([0.0] * 8),
            "",
            "",
            False,
            "",
            False,
            "已切换到新增角色：填写不同的角色名称并上传参考音频，再点击保存。已有角色会保留。",
            gr.update(value=None),
        )

    def export_voice_bundle_event(selected_voice, export_all):
        names = None if bool(export_all) else [str(selected_voice or "").strip()]
        if names is not None and not names[0]:
            raise gr.Error("请选择一个角色，或勾选导出全部音色。")
        target = (
            data_dir
            / "exports"
            / f"T8star-Aix-voices-{time.strftime('%Y%m%d-%H%M%S')}"
        )
        try:
            bundle = voice_library.export_bundle(target, names)
        except Exception as exc:
            raise gr.Error(f"导出音色包失败：{exc}") from exc
        return str(bundle), f"已导出可供桌面端和 ComfyUI 共用的音色包：{bundle.name}"

    def import_voice_bundle_event(bundle_path, conflict_mode):
        if not bundle_path:
            raise gr.Error("请先选择 .t8voice.zip 音色包。")
        try:
            imported = voice_library.import_bundle(bundle_path, conflict=str(conflict_mode))
        except Exception as exc:
            raise gr.Error(f"导入音色包失败：{exc}") from exc
        choices = voice_choices()
        names = "、".join(item.name for item in imported) or "没有新增角色"
        return (
            voice_rows(),
            gr.update(choices=choices, value=imported[0].name if imported else None),
            gr.update(choices=choices),
            gr.update(choices=choices),
            f"音色包导入完成：{names}",
        )

    def delete_voice_event(name, single_selected=None):
        if not name:
            raise gr.Error("请先选择要删除的角色。")
        try:
            removed = voice_library.delete(name)
        except KeyError as exc:
            raise gr.Error(str(exc)) from exc
        choices = voice_choices()
        deleted_single_selection = (
            str(single_selected or "").strip().casefold() == removed.name.casefold()
        )
        return (
            voice_rows(),
            gr.update(choices=choices, value=None),
            gr.update(choices=choices),
            gr.update(
                choices=choices,
                value=None if deleted_single_selection else single_selected,
            ),
            None if deleted_single_selection else gr.update(),
            (
                f"已删除当前单句音色“{removed.name}”，请重新选择或上传参考音频。"
                if deleted_single_selection
                else f"音色库已更新，共 {len(choices)} 个角色。"
            ),
            False,
            f"已删除角色音色：{removed.name}",
        )

    def import_script_event(path):
        if not path:
            raise gr.Error("请先选择 SRT、TXT 或 JSON 文件。")
        source = Path(path)
        try:
            content = source.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            content = source.read_text(encoding="gb18030")
        script_type = "srt" if source.suffix.lower() == ".srt" else "batch"
        return content, script_type

    def parse_dialogue(script_type, script, default_role, default_language):
        parser = parse_srt if script_type == "srt" else parse_batch_script
        return parser(script, default_role, default_language)

    def preview_dialogue_event(script_type, script, default_role, default_language):
        try:
            lines = parse_dialogue(script_type, script, default_role, default_language)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        missing = missing_roles(lines, voice_choices())
        rows = timeline_rows(lines)
        status = f"已解析 {len(lines)} 条台词。"
        if missing:
            status += " 缺少角色音色：" + "、".join(missing)
        else:
            status += " 所有角色均已映射。"
        return rows, render_timeline_html(lines), status

    def export_editable_timeline_event(
        script_type,
        script,
        default_role,
        default_language,
        edited_rows,
        file_format,
    ):
        try:
            parsed = parse_dialogue(script_type, script, default_role, default_language)
            lines = apply_timeline_edits(parsed, edited_rows)
            normalized_format = str(file_format or "json").strip().lower()
            content = editable_timeline_document(lines, script_type, normalized_format)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        export_dir = data_dir / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        target = export_dir / (
            f"T8star-Aix-editable-timeline-{time.strftime('%Y%m%d-%H%M%S')}"
            f"-{uuid.uuid4().hex[:6]}."
            f"{normalized_format}"
        )
        encoding = "utf-8-sig" if normalized_format == "csv" else "utf-8"
        try:
            target.write_text(content, encoding=encoding)
        except OSError as exc:
            raise gr.Error(f"可编辑时间轴写入失败：{exc}") from exc
        return str(target), f"已导出 {len(lines)} 条可编辑时间轴：{target.name}"

    def import_editable_timeline_event(path, default_role, default_language):
        if not path:
            raise gr.Error("请先选择 .json 或 .csv 可编辑时间轴文件。")
        source = Path(path)
        if source.suffix.lower() not in {".json", ".csv"}:
            raise gr.Error("只支持 .json 或 .csv 可编辑时间轴文件。")
        try:
            if source.stat().st_size > TIMELINE_DOCUMENT_MAX_BYTES:
                raise gr.Error("可编辑时间轴文件不能超过 4 MiB。")
            content = source.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            content = source.read_text(encoding="gb18030")
        except OSError as exc:
            raise gr.Error(f"可编辑时间轴读取失败：{exc}") from exc
        try:
            script_type, lines = parse_editable_timeline_document(
                content,
                source.suffix,
                default_role,
                default_language,
            )
            script_type, script = editable_timeline_script(lines, script_type)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        return (
            script_type,
            script,
            timeline_rows(lines),
            render_timeline_html(lines),
            f"已导入 {len(lines)} 条可编辑时间轴；表格内容会用于下一次生成。",
            1,
        )

    def refresh_timeline_event(
        script_type,
        script,
        default_role,
        default_language,
        edited_rows,
        generation_report,
    ):
        try:
            parsed = parse_dialogue(script_type, script, default_role, default_language)
            lines = apply_timeline_edits(parsed, edited_rows)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        reports = timeline_reports_with_edits(lines, generation_report)
        return render_timeline_html(lines, reports), f"时间轴已自动刷新，共 {len(lines)} 条；编辑会用于下一次生成或单句重做。"

    def timeline_reports_with_edits(lines, generation_report):
        try:
            payload = json.loads(str(generation_report or ""))
            source = payload.get("lines") if isinstance(payload, dict) else []
        except (TypeError, json.JSONDecodeError):
            source = []
        report_map = {
            int(item.get("index", position)): dict(item)
            for position, item in enumerate(source or (), 1)
            if isinstance(item, dict)
        }
        reports = []
        for line in lines:
            item = report_map.get(line.index)
            if not item:
                continue
            # A report from the previous order/text must never lend its audio
            # duration or ASR timing to newly edited content.
            if item.get("text") is not None and str(item.get("text")) != line.text:
                continue
            if item.get("role") is not None and str(item.get("role")) != line.role:
                continue
            if item.get("language") is not None and str(item.get("language")).upper() != line.language:
                continue
            timeline = dict(item.get("timeline") or {})
            if line.start_ms is not None and line.end_ms is not None:
                timeline.update(
                    actual_start_ms=int(line.start_ms),
                    actual_end_ms=int(line.end_ms),
                )
            item["timeline"] = timeline
            reports.append(item)
        return reports

    def apply_timeline_drag_event(
        script_type,
        script,
        default_role,
        default_language,
        edited_rows,
        drag_payload,
        generation_report,
    ):
        try:
            parsed = parse_dialogue(script_type, script, default_role, default_language)
            lines = apply_timeline_edits(parsed, edited_rows)
            lines, drag = apply_timeline_drag_payload(lines, drag_payload)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        reports = timeline_reports_with_edits(lines, generation_report)
        snapped = drag.get("snapped_to_ms")
        action = {
            "move": "已平移",
            "resize_start": "已修改左边界",
            "resize_end": "已修改右边界",
            "select": "已选择",
        }[drag["mode"]]
        status = (
            f"{action}第 {drag['index']} 条：{drag['start_ms']}–{drag['end_ms']}ms；"
            "已同步上方表格。可直接重新混音，或单独重做该句。"
        )
        if snapped is not None:
            status += f" 已吸附到 {int(round(float(snapped)))}ms。"
        return (
            timeline_rows(lines),
            render_timeline_html(lines, reports),
            status,
            drag["index"],
        )

    def move_dialogue_line_event(
        script_type,
        script,
        default_role,
        default_language,
        edited_rows,
        selected_line_number,
        generation_report,
        direction,
    ):
        try:
            parsed = parse_dialogue(script_type, script, default_role, default_language)
            apply_timeline_edits(parsed, edited_rows)
            moved_rows, new_line_number, moved = move_timeline_row(
                edited_rows,
                selected_line_number,
                int(direction),
            )
            lines = apply_timeline_edits(parsed, moved_rows)
        except (TypeError, ValueError) as exc:
            raise gr.Error(str(exc)) from exc
        if not moved:
            edge = "第一条" if int(direction) < 0 else "最后一条"
            status = f"所选台词已经是{edge}，顺序未改变。"
        else:
            action = "上移" if int(direction) < 0 else "下移"
            status = (
                f"已将所选台词{action}到第 {new_line_number} 条，并自动重新编号。"
                "角色、语言、台词和情感已一起移动；原有 SRT 时间槽保持原位。"
            )
        # Previous reports describe audio from the old order, so do not bind
        # their durations or ASR results to the reordered text.
        return moved_rows, render_timeline_html(lines), status, new_line_number

    def move_dialogue_line_up_event(*args):
        return move_dialogue_line_event(*args, -1)

    def move_dialogue_line_down_event(*args):
        return move_dialogue_line_event(*args, 1)

    def suggest_dialogue_emotions_event(
        script_type,
        script,
        default_role,
        default_language,
        edited_rows,
        context_window,
        overwrite_existing,
        progress=gr.Progress(),
    ):
        """Write suggestions into the editable table without starting synthesis."""

        try:
            parsed = parse_dialogue(script_type, script, default_role, default_language)
            lines = apply_timeline_edits(parsed, edited_rows)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        ensure_model()
        had_qwen = getattr(tts, "qwen_emo", None) is not None
        released_temporary_qwen = False
        try:
            tts.ensure_qwen_emotion()
            if getattr(tts, "qwen_emo", None) is None:
                raise RuntimeError("QwenEmotion 加载后仍不可用。")

            def update_progress(position, total, line):
                if line is None:
                    progress(1.0, desc="上下文情感分析完成，等待用户确认")
                    return
                progress(
                    (position, max(1, total)),
                    desc=f"分析第 {getattr(line, 'index', position + 1)} 条情感：{getattr(line, 'role', '')}",
                )

            suggested, report = suggest_context_emotions(
                lines,
                tts.qwen_emo.inference,
                context_window=int(context_window),
                overwrite_existing=bool(overwrite_existing),
                progress=update_progress,
            )
        except Exception as exc:
            raise gr.Error(
                "上下文情感分析失败："
                f"{type(exc).__name__}: {exc}。可切换到显存更充足的模式后重试，"
                "或继续在时间轴最后一列手工填写 text:/vector:。"
            ) from exc
        finally:
            if not had_qwen and getattr(tts, "qwen_emo", None) is not None:
                tts.qwen_emo = None
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                released_temporary_qwen = True
        report["temporary_qwen_released"] = released_temporary_qwen
        report["instruction"] = (
            "建议已写入可编辑时间轴最后一列；请逐行确认、修改或清空，"
            "只有点击“生成全部台词”后才会开始合成。"
        )
        status = (
            f"已分析 {report['classified_count']} 条上下文情感，"
            f"保留 {report['preserved_count']} 条已有人工设置。"
            " 建议仅写入表格，尚未生成音频；请确认后再点击生成。"
        )
        return (
            timeline_rows(suggested),
            render_timeline_html(suggested),
            status,
            json.dumps(report, ensure_ascii=False, indent=2),
        )

    def load_dialogue_task_editor_event(task_id):
        task_id = str(task_id or "").strip()
        if not task_id:
            return tuple(gr.update() for _ in range(9))
        try:
            task = load_task(output_dir, task_id)
            saved = task.get("settings") or {}
            task_script_type = str(task.get("script_type") or "batch")
            task_script = str(task.get("script") or "")
            task_default_role = saved.get("default_role", "旁白")
            task_default_language = saved.get("default_language", "ZH")
            parsed = parse_dialogue(
                task_script_type,
                task_script,
                task_default_role,
                task_default_language,
            )
            lines = apply_timeline_edits(parsed, saved.get("timeline_rows"))
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        saved_lines = task.get("lines") or {}
        reports = [
            dict((saved_lines.get(str(line.index)) or {}).get("report") or line.to_dict())
            for line in lines
        ]
        report_payload = {"lines": reports}
        report_file = Path(str(task.get("report_file") or ""))
        if report_file.is_file():
            try:
                loaded_report = json.loads(report_file.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_report, dict):
                    report_payload = loaded_report
            except (OSError, json.JSONDecodeError):
                pass
        return (
            task_script_type,
            task_script,
            task_default_role,
            task_default_language,
            timeline_rows(lines),
            saved.get("timeline_policy", "shift"),
            render_timeline_html(lines, reports),
            f"任务 {task_id} 已载入；编辑表格会自动刷新轨道，选中一行后可单独重做并合入。",
            json.dumps(report_payload, ensure_ascii=False, indent=2),
        )

    def export_dialogue_project_event(task_id):
        task_id = str(task_id or "").strip()
        if not task_id:
            raise gr.Error("请先选择一个已保存任务。")
        target = (
            data_dir
            / "exports"
            / f"T8star-Aix-{task_id}-{time.strftime('%Y%m%d-%H%M%S')}"
        )
        try:
            project = export_project(output_dir, task_id, voice_library, target)
        except Exception as exc:
            raise gr.Error(f"导出完整配音工程失败：{exc}") from exc
        return str(project), f"完整工程已导出：{project.name}。其中包含任务、参数、时间轴、逐句音频、报告和所用音色。"

    def import_dialogue_project_event(project_path, voice_conflict):
        if not project_path:
            raise gr.Error("请先选择 .indextts-project.zip 工程包。")
        try:
            result = import_project(
                project_path,
                output_dir,
                voice_library,
                voice_conflict=str(voice_conflict),
            )
            loaded = list(load_dialogue_task_editor_event(result["task_id"]))
        except Exception as exc:
            raise gr.Error(f"导入完整配音工程失败：{exc}") from exc
        imported_voices = "、".join(result["imported_voices"]) or "无（使用了现有音色或工程未包含音色）"
        loaded[7] = (
            f"工程已导入为任务 {result['task_id']}；导入音色：{imported_voices}。"
            "可以继续未完成任务、单句重做或直接重新混音。"
        )
        choices = voice_choices()
        return (
            gr.update(choices=task_choices(output_dir), value=result["task_id"]),
            *loaded,
            voice_rows(),
            gr.update(choices=choices),
            gr.update(choices=choices),
        )

    def select_timeline_row_event(edited_rows, event: gr.SelectData):
        if isinstance(edited_rows, dict):
            rows = list(edited_rows.get("data") or [])
        elif hasattr(edited_rows, "values") and hasattr(edited_rows.values, "tolist"):
            rows = edited_rows.values.tolist()
        else:
            rows = list(edited_rows or [])
        index = event.index
        row_position = int(index[0] if isinstance(index, (tuple, list)) else index)
        if row_position < 0 or row_position >= len(rows):
            raise gr.Error("请选择时间轴中的有效台词行。")
        try:
            line_number = int(float(rows[row_position][0]))
        except (TypeError, ValueError, IndexError) as exc:
            raise gr.Error("所选时间轴行缺少有效台词序号。") from exc
        return line_number, f"已选择第 {line_number} 条；修改台词后点击“重做选中/指定句并重新合并”。"

    def asr_proofread_event(audio_path, expected_text, language, backend, model_name, device, threshold):
        if not audio_path:
            raise gr.Error("请先生成或上传需要校对的音频。")
        if not str(expected_text or "").strip():
            raise gr.Error("请输入用于比对的原始文本。")
        try:
            transcript = transcribe_audio_file(
                audio_path,
                language=language,
                backend=backend,
                model_name=model_name,
                device=device,
                download_root=data_dir / "asr_models",
            )
            review = review_transcript(expected_text, transcript["text"], language, threshold)
        except Exception as exc:
            raise gr.Error(f"ASR 校对失败：{str(exc).strip() or type(exc).__name__}") from exc
        payload = {**transcript, **review}
        verdict = "通过" if review["passed"] else "需复核"
        metric_name = review["metric"].upper()
        differences = review.get("differences") or []
        if differences:
            rows = ["| 类型 | 原文 | 识别 |", "|---|---|---|"]
            for item in differences:
                rows.append(f"| {item['operation']} | {item['expected'] or '∅'} | {item['recognized'] or '∅'} |")
            diff_markdown = "\n".join(rows)
        else:
            diff_markdown = "未发现归一化后的文本差异。"
        status = f"{verdict} · 相似度 {review['similarity']:.1%} · {metric_name} {review['metric_error_rate']:.3f} · {transcript['backend']}"
        waveform, sample_rate = load_audio_file(audio_path)
        alignment = waveform_html(
            waveform,
            sample_rate,
            transcript.get("word_timestamps") or [],
        )
        return (
            transcript["text"],
            status,
            diff_markdown,
            json.dumps(payload, ensure_ascii=False, indent=2),
            alignment,
        )

    def inspect_reference_event(audio_path, auto_prepare, maximum_seconds, padding_ms):
        if not audio_path:
            raise gr.Error("请先从已保存音色库选择角色，或上传/录制音色参考音频。")
        try:
            waveform, sample_rate = load_audio_file(audio_path)
            if bool(auto_prepare):
                prepared, report = prepare_reference_audio(
                    waveform,
                    sample_rate,
                    max_seconds=float(maximum_seconds),
                    padding_ms=int(padding_ms),
                )
                prepared_dir = data_dir / "prepared_references"
                prepared_dir.mkdir(parents=True, exist_ok=True)
                prepared_path = prepared_dir / f"reference_{uuid.uuid4().hex[:12]}.wav"
                save_audio_file(prepared_path, prepared, sample_rate)
                output_path = str(prepared_path)
                display_waveform = prepared
            else:
                quality = analyze_reference_audio(waveform, sample_rate)
                report = {
                    "original": quality,
                    "prepared": quality,
                    "trimmed": False,
                    "selected_start_seconds": 0.0,
                    "selected_end_seconds": quality["duration_seconds"],
                }
                output_path = str(audio_path)
                display_waveform = waveform
        except Exception as exc:
            raise gr.Error(f"参考音频检测失败：{str(exc).strip() or type(exc).__name__}") from exc
        return (
            output_path,
            render_reference_quality_summary(
                report["prepared"],
                prepared=bool(report.get("trimmed")),
            ),
            json.dumps(report, ensure_ascii=False, indent=2),
            waveform_html(display_waveform, sample_rate),
        )

    def analyze_reference_event(audio_path):
        if not audio_path:
            return (
                render_reference_quality_summary(),
                "",
                '<div class="t8-timeline-empty">选择音色后显示参考音频波形。</div>',
            )
        try:
            waveform, sample_rate = load_audio_file(audio_path)
            quality = analyze_reference_audio(waveform, sample_rate)
            report = {
                "original": quality,
                "prepared": quality,
                "trimmed": False,
                "selected_start_seconds": 0.0,
                "selected_end_seconds": quality["duration_seconds"],
            }
            return (
                render_reference_quality_summary(quality),
                json.dumps(report, ensure_ascii=False, indent=2),
                waveform_html(waveform, sample_rate),
            )
        except Exception as exc:
            message = str(exc).strip() or type(exc).__name__
            return (
                '<div class="t8-reference-summary bad"><strong>参考音频无法读取</strong>'
                f'<span>{html_lib.escape(message)}</span></div>',
                json.dumps({"error": message}, ensure_ascii=False, indent=2),
                '<div class="t8-timeline-empty">音频读取失败，无法显示波形。</div>',
            )

    def probe_audiocpp_event(executable):
        if not str(executable or "").strip():
            executable = audiocpp_component_status(data_dir).get("executable")
        return json.dumps(probe_audiocpp(executable), ensure_ascii=False, indent=2)

    def audiocpp_status_event():
        status = audiocpp_component_status(data_dir)
        return (
            status.get("executable") or gr.update(),
            status.get("modelPath") or gr.update(),
            status.get("installedBackend") or gr.update(),
            json.dumps(status, ensure_ascii=False, indent=2),
        )

    def _audiocpp_progress(progress):
        def callback(event):
            percent = max(0.0, min(100.0, float(event.get("percent") or 0.0)))
            progress(percent / 100.0, desc=str(event.get("message") or event.get("label") or "audio.cpp"))

        return callback

    def install_audiocpp_runtime_event(backend, progress=gr.Progress()):
        try:
            result = install_audiocpp_runtime(
                data_dir, str(backend), callback=_audiocpp_progress(progress)
            )
            status = audiocpp_component_status(data_dir)
        except Exception as exc:
            raise gr.Error(f"安装 audio.cpp 运行时失败：{exc}") from exc
        return (
            status.get("executable") or result.get("executable"),
            status.get("modelPath") or gr.update(),
            status.get("installedBackend") or str(backend),
            json.dumps(status, ensure_ascii=False, indent=2),
        )

    def install_audiocpp_model_event(quantization, progress=gr.Progress()):
        try:
            result = install_audiocpp_model(
                data_dir,
                str(quantization),
                callback=_audiocpp_progress(progress),
            )
            status = audiocpp_component_status(data_dir)
        except Exception as exc:
            raise gr.Error(f"下载 audio.cpp GGUF 模型失败：{exc}") from exc
        return (
            status.get("executable") or gr.update(),
            status.get("modelPath") or result.get("modelPath"),
            status.get("installedBackend") or gr.update(),
            json.dumps(status, ensure_ascii=False, indent=2),
        )

    def install_audiocpp_all_event(backend, quantization, progress=gr.Progress()):
        callback = _audiocpp_progress(progress)
        try:
            runtime = install_audiocpp_runtime(data_dir, str(backend), callback=callback)
            model = install_audiocpp_model(
                data_dir, str(quantization), callback=callback
            )
            status = audiocpp_component_status(data_dir)
        except Exception as exc:
            raise gr.Error(f"一键安装 audio.cpp 完整组件失败：{exc}") from exc
        status["lastInstall"] = {"runtime": runtime, "model": model}
        return (
            status.get("executable"),
            status.get("modelPath"),
            status.get("installedBackend") or str(backend),
            json.dumps(status, ensure_ascii=False, indent=2),
        )

    def generate_audiocpp_event(
        executable,
        model_dir,
        speaker_audio,
        source_text,
        source_language,
        backend,
        duration,
        emotion_text,
        memory_saver,
    ):
        if not speaker_audio:
            raise gr.Error("audio.cpp 实验后端需要音色参考 WAV。")
        installed = audiocpp_component_status(data_dir, verify_hash=True)
        executable = str(executable or installed.get("executable") or "").strip()
        model_dir = str(model_dir or installed.get("modelPath") or "").strip()

        def managed_path_key(value):
            return str(Path(str(value)).expanduser().resolve()).casefold() if str(value).strip() else ""

        managed_executable_values = {
            managed_path_key(installed.get("executable")),
            managed_path_key((installed.get("runtime") or {}).get("executable")),
        }
        managed_model_values = {
            managed_path_key(installed.get("modelPath")),
            managed_path_key((installed.get("model") or {}).get("modelPath")),
        }
        executable_is_managed = not executable or managed_path_key(executable) in managed_executable_values
        model_is_managed = not model_dir or managed_path_key(model_dir) in managed_model_values
        if executable_is_managed and not installed.get("runtimeReady"):
            raise gr.Error(
                "已安装的 audio.cpp 运行时缺失或校验失败，请在组件区重新安装。"
            )
        if model_is_managed and not installed.get("modelReady"):
            raise gr.Error(
                "已安装的 audio.cpp GGUF 模型缺失或校验失败，请重新下载/校验模型。"
            )
        if executable_is_managed:
            executable = str(installed.get("executable") or executable)
        if model_is_managed:
            model_dir = str(installed.get("modelPath") or model_dir)
        installed_backend = str(installed.get("installedBackend") or "").strip()
        if executable_is_managed and installed_backend:
            backend = installed_backend
        target = output_dir / f"audiocpp_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.wav"
        try:
            report = run_audiocpp(
                executable,
                model_dir,
                speaker_audio,
                target,
                source_text,
                source_language,
                backend=str(backend),
                duration_factor=float(duration),
                memory_saver=bool(memory_saver),
                emotion_text=str(emotion_text or ""),
            )
        except Exception as exc:
            raise gr.Error(f"audio.cpp 实验推理失败：{str(exc).strip() or type(exc).__name__}") from exc
        return str(target), json.dumps(report, ensure_ascii=False, indent=2)

    def profile_pronunciation_entries(raw: str, language: str) -> list[PronunciationEntry]:
        entries: list[PronunciationEntry] = []
        for row in str(raw or "").splitlines():
            value = row.strip()
            if not value or value.startswith("#"):
                continue
            parts = [part.strip() for part in value.split("|")]
            if len(parts) >= 2:
                entries.append(PronunciationEntry(parts[0], parts[1], parts[2] if len(parts) >= 3 else language))
        return entries

    def generate_dialogue_event(
        script_type,
        script,
        default_role,
        default_language,
        edited_timeline_rows,
        timeline_policy,
        fit_slots,
        slot_duration_mode,
        fit_tolerance,
        batch_gap,
        dialogue_segmentation_mode,
        dialogue_max_text_tokens,
        dialogue_pause_preset,
        dialogue_comma_pause_ms,
        dialogue_sentence_pause_ms,
        dialogue_paragraph_pause_ms,
        dialogue_postprocess_preset,
        dialogue_postprocess_strength,
        dialogue_seed,
        dialogue_diffusion_steps,
        dialogue_inference_cfg_rate,
        dialogue_cfm_temperature,
        dialogue_asr_enabled,
        dialogue_asr_backend,
        dialogue_asr_model,
        dialogue_asr_device,
        dialogue_asr_threshold,
        dialogue_asr_retry_count,
        subtitle_timing_mode,
        subtitle_text_mode,
        subtitle_include_role,
        resume_task_id,
        force_line_number,
        progress=gr.Progress(),
    ):
        generation_cancellation.begin()
        resume_task_id = str(resume_task_id or "").strip()
        force_line_number = int(force_line_number or 0)
        requested_timeline_rows = edited_timeline_rows
        task = None
        if resume_task_id:
            try:
                task = load_task(output_dir, resume_task_id)
            except ValueError as exc:
                raise gr.Error(str(exc)) from exc
            saved = task.get("settings") or {}
            script_type = task.get("script_type", script_type)
            script = task.get("script", script)
            default_role = saved.get("default_role", default_role)
            default_language = saved.get("default_language", default_language)
            if force_line_number and requested_timeline_rows is not None:
                try:
                    has_requested_rows = len(requested_timeline_rows) > 0
                except TypeError:
                    has_requested_rows = True
                edited_timeline_rows = (
                    requested_timeline_rows
                    if has_requested_rows
                    else saved.get("timeline_rows", requested_timeline_rows)
                )
            else:
                edited_timeline_rows = saved.get("timeline_rows", requested_timeline_rows)
            timeline_policy = saved.get("timeline_policy", timeline_policy)
            fit_slots = saved.get("fit_slots", fit_slots)
            slot_duration_mode = saved.get("slot_duration_mode", slot_duration_mode)
            fit_tolerance = saved.get("fit_tolerance", fit_tolerance)
            batch_gap = saved.get("batch_gap", batch_gap)
            dialogue_segmentation_mode = saved.get("segmentation_mode", dialogue_segmentation_mode)
            dialogue_max_text_tokens = saved.get("max_text_tokens", dialogue_max_text_tokens)
            dialogue_pause_preset = saved.get("pause_preset", dialogue_pause_preset)
            dialogue_comma_pause_ms = saved.get("comma_pause_ms", dialogue_comma_pause_ms)
            dialogue_sentence_pause_ms = saved.get("sentence_pause_ms", dialogue_sentence_pause_ms)
            dialogue_paragraph_pause_ms = saved.get("paragraph_pause_ms", dialogue_paragraph_pause_ms)
            dialogue_postprocess_preset = saved.get("postprocess_preset", dialogue_postprocess_preset)
            dialogue_postprocess_strength = saved.get("postprocess_strength", dialogue_postprocess_strength)
            dialogue_seed = saved.get("seed", dialogue_seed)
            dialogue_diffusion_steps = saved.get("diffusion_steps", dialogue_diffusion_steps)
            dialogue_inference_cfg_rate = saved.get("inference_cfg_rate", dialogue_inference_cfg_rate)
            dialogue_cfm_temperature = saved.get("cfm_temperature", dialogue_cfm_temperature)
            dialogue_asr_enabled = saved.get("asr_enabled", dialogue_asr_enabled)
            dialogue_asr_backend = saved.get("asr_backend", dialogue_asr_backend)
            dialogue_asr_model = saved.get("asr_model", dialogue_asr_model)
            dialogue_asr_device = saved.get("asr_device", dialogue_asr_device)
            dialogue_asr_threshold = saved.get("asr_threshold", dialogue_asr_threshold)
            dialogue_asr_retry_count = saved.get("asr_retry_count", dialogue_asr_retry_count)
            subtitle_timing_mode = saved.get("subtitle_timing_mode", subtitle_timing_mode)
            subtitle_text_mode = saved.get("subtitle_text_mode", subtitle_text_mode)
            subtitle_include_role = saved.get("subtitle_include_role", subtitle_include_role)
        try:
            lines = parse_dialogue(script_type, script, default_role, default_language)
            lines = apply_timeline_edits(lines, edited_timeline_rows)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        dialogue_asr_retry_count = max(0, int(dialogue_asr_retry_count or 0))
        dialogue_review_enabled = bool(dialogue_asr_enabled or dialogue_asr_retry_count > 0)
        if dialogue_review_enabled and not asr_available(
            str(dialogue_asr_backend),
            download_root=data_dir / "asr_models",
            language="AUTO",
        ):
            raise gr.Error("所选 ASR 后端不可用；请安装 openai-whisper / faster-whisper，或切换后端。")
        if force_line_number and not resume_task_id:
            raise gr.Error("单句重试前请先选择一个已保存任务。")
        if force_line_number and not 1 <= force_line_number <= len(lines):
            raise gr.Error(f"台词序号必须在 1 到 {len(lines)} 之间。")
        if force_line_number:
            saved_rows = (task.get("settings") or {}).get("timeline_rows")
            saved_lines_for_comparison = apply_timeline_edits(
                parse_dialogue(script_type, script, default_role, default_language),
                saved_rows,
            )
            changed_other_lines = [
                current.index
                for current, previous in zip(lines, saved_lines_for_comparison)
                if current.index != force_line_number
                and (
                    current.role != previous.role
                    or current.language != previous.language
                    or current.text != previous.text
                    or current.duration_factor != previous.duration_factor
                )
            ]
            if changed_other_lines:
                numbers = "、".join(str(item) for item in changed_other_lines)
                raise gr.Error(
                    f"第 {numbers} 条也修改了会影响声音的内容；请分别重做这些台词，或点“生成全部台词”。"
                )
        profiles = {item.name: item for item in voice_library.list()}
        missing = missing_roles(lines, profiles)
        if missing:
            raise gr.Error("请先在“角色音色库”中保存这些角色：" + "、".join(missing))

        total_lines = len(lines)

        def dock_progress(completed: int, phase: str, detail: str):
            return (
                *(gr.skip() for _ in range(9)),
                render_dialogue_dock_progress(completed, total_lines, phase, detail),
            )

        yield dock_progress(0, "正在准备", f"共 {total_lines} 条台词，正在校验任务与音色")

        run_id = resume_task_id or f"dialogue_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        session_dir = output_dir / run_id
        session_dir.mkdir(parents=True, exist_ok=bool(resume_task_id))
        if force_line_number:
            incomplete = []
            saved_lines = task.get("lines") or {}
            for saved_script_line in lines:
                if saved_script_line.index == force_line_number:
                    continue
                saved_line = saved_lines.get(str(saved_script_line.index)) or {}
                saved_profile = profiles[saved_script_line.role]
                saved_file = session_dir / (
                    f"{saved_script_line.index:04d}_"
                    f"{safe_voice_file_stem(saved_profile.name, saved_profile.profile_id)}.wav"
                )
                if saved_line.get("status") != "completed" or not saved_file.is_file():
                    incomplete.append(saved_script_line.index)
            if incomplete:
                detail = "、".join(str(index) for index in incomplete[:8])
                suffix = "……" if len(incomplete) > 8 else ""
                raise gr.Error(
                    f"任务还有未完成台词（{detail}{suffix}），请先点“继续未完成任务”，完成后再单句重试。"
                )
        clips: list[torch.Tensor] = []
        clip_paths: list[Path] = []
        report_lines: list[dict] = []
        sample_rate: int | None = None
        sampling_values = {
            "do_sample": True,
            "top_p": 0.8,
            "top_k": 30,
            "num_beams": 3,
            "repetition_penalty": 10.0,
            "length_penalty": 0.0,
        }
        dialogue_seed = int(dialogue_seed)
        dialogue_diffusion_steps = int(dialogue_diffusion_steps)
        dialogue_inference_cfg_rate = float(dialogue_inference_cfg_rate)
        dialogue_cfm_temperature = float(dialogue_cfm_temperature)
        dialogue_asr_threshold = float(dialogue_asr_threshold)
        task_settings = {
            "default_role": default_role,
            "default_language": default_language,
            "timeline_policy": timeline_policy,
            "fit_slots": bool(fit_slots),
            "slot_duration_mode": slot_duration_mode,
            "fit_tolerance": int(fit_tolerance),
            "batch_gap": int(batch_gap),
            "segmentation_mode": dialogue_segmentation_mode,
            "max_text_tokens": int(dialogue_max_text_tokens),
            "pause_preset": dialogue_pause_preset,
            "comma_pause_ms": int(dialogue_comma_pause_ms),
            "sentence_pause_ms": int(dialogue_sentence_pause_ms),
            "paragraph_pause_ms": int(dialogue_paragraph_pause_ms),
            "postprocess_preset": dialogue_postprocess_preset,
            "postprocess_strength": float(dialogue_postprocess_strength),
            "seed": dialogue_seed,
            "diffusion_steps": dialogue_diffusion_steps,
            "inference_cfg_rate": dialogue_inference_cfg_rate,
            "cfm_temperature": dialogue_cfm_temperature,
            "timeline_rows": timeline_rows(lines),
            "asr_enabled": bool(dialogue_asr_enabled),
            "asr_backend": str(dialogue_asr_backend),
            "asr_model": str(dialogue_asr_model),
            "asr_device": str(dialogue_asr_device),
            "asr_threshold": dialogue_asr_threshold,
            "asr_retry_count": dialogue_asr_retry_count,
            "subtitle_timing_mode": str(subtitle_timing_mode),
            "subtitle_text_mode": str(subtitle_text_mode),
            "subtitle_include_role": bool(subtitle_include_role),
        }
        if task is None:
            task = create_task(
                output_dir,
                run_id,
                script_type=script_type,
                script=script,
                settings=task_settings,
                line_count=len(lines),
            )
        else:
            task["settings"] = task_settings
            task = set_task_status(output_dir, task, "running")
        performance_measurement = start_runtime_measurement()

        def review_line_audio(path: Path, line, language_value: str) -> dict | None:
            if not dialogue_review_enabled:
                return None
            try:
                transcript = transcribe_audio_file(
                    path,
                    language=language_value,
                    backend=str(dialogue_asr_backend),
                    model_name=str(dialogue_asr_model),
                    device=str(dialogue_asr_device),
                    download_root=data_dir / "asr_models",
                )
                review = review_transcript(
                    line.text,
                    transcript["text"],
                    language_value,
                    dialogue_asr_threshold,
                )
                return {**transcript, **review}
            except Exception as exc:
                return {
                    "expected_text": line.text,
                    "recognized_text": "",
                    "passed": False,
                    "similarity": 0.0,
                    "threshold": dialogue_asr_threshold,
                    "language": language_value,
                    "backend": str(dialogue_asr_backend),
                    "model": str(dialogue_asr_model),
                    "error": str(exc).strip() or type(exc).__name__,
                }

        for offset, line in enumerate(lines):
            progress((offset / max(len(lines), 1)), desc=f"生成第 {offset + 1}/{len(lines)} 条：{line.role}")
            yield dock_progress(
                offset,
                f"正在生成 {offset + 1}/{total_lines}",
                f"当前角色：{line.role}｜{line.text[:36]}",
            )
            profile = profiles[line.role]
            target = session_dir / (
                f"{line.index:04d}_{safe_voice_file_stem(profile.name, profile.profile_id)}.wav"
            )
            saved_line = (task.get("lines") or {}).get(str(line.index)) or {}
            should_reuse = bool(
                saved_line.get("status") == "completed"
                and target.is_file()
                and force_line_number != line.index
            )
            if should_reuse:
                cached_waveform, cached_rate = load_audio_file(target)
                cached_clip = cached_waveform.unsqueeze(0)
                if sample_rate is None:
                    sample_rate = int(cached_rate)
                elif sample_rate != int(cached_rate):
                    raise gr.Error("已恢复的逐句音频采样率不一致，无法合并。")
                clips.append(cached_clip)
                clip_paths.append(target)
                cached_report = dict(saved_line.get("report") or {})
                cached_report.setdefault("file", str(target))
                cached_report["restored_from_task"] = True
                if dialogue_review_enabled and not cached_report.get("asr"):
                    progress(
                        (offset / max(len(lines), 1)),
                        desc=f"ASR 校对第 {offset + 1}/{len(lines)} 条",
                    )
                    cached_report["asr"] = review_line_audio(
                        target,
                        line,
                        line.language or profiles[line.role].language,
                    )
                    task = update_task_line(
                        output_dir,
                        task,
                        line.index,
                        status="completed",
                        file=str(target),
                        report=cached_report,
                    )
                report_lines.append(cached_report)
                yield dock_progress(
                    offset + 1,
                    f"已恢复 {offset + 1}/{total_lines}",
                    f"已复用角色 {line.role} 的缓存音频",
                )
                continue
            ensure_model()
            task = update_task_line(
                output_dir,
                task,
                line.index,
                status="running",
                file=str(target),
            )
            language_value = line.language or profile.language
            pronunciation_result = process_pronunciation_text(
                line.text,
                language_value,
                profile_pronunciation_entries(profile.pronunciation_dictionary, language_value),
                strict=True,
                pinyin_vocab_path=exact_vocab_path,
            )
            try:
                resolved_emotion, emotion_source = line_emotion_kwargs(
                    tts, profile, line, qwen_emotion_available
                )
            except ValueError as exc:
                raise gr.Error(str(exc)) from exc
            line_plan = build_desktop_plan(
                tts,
                pronunciation_result.text,
                language_value,
                str(dialogue_segmentation_mode),
                int(dialogue_max_text_tokens),
                str(dialogue_pause_preset),
                int(dialogue_comma_pause_ms),
                int(dialogue_sentence_pause_ms),
                int(dialogue_paragraph_pause_ms),
            )
            line_long_text_guard_reports: list[dict] = []
            repeat_guard_available = bool(
                line_plan.chunks
                and separate_repeated_characters(
                    line_plan.chunks[-1].text,
                    language_value,
                )
                != line_plan.chunks[-1].text
            )

            def infer_line(
                factor: float,
                native_target_seconds: float | None = None,
                seed_offset: int = 0,
                terminal_punctuation_guard: bool = False,
                repeated_character_guard: bool = False,
            ):
                def infer_once():
                    tts.gr_progress = progress
                    waveforms = []
                    rate_value = None
                    native_chunk_durations = (
                        allocate_native_chunk_durations(line_plan, native_target_seconds)
                        if native_target_seconds is not None
                        else (None,) * len(line_plan.chunks)
                    )
                    with safe_gpt_acceleration(sampling_values, line_plan) as (disabled, guarded):
                        for chunk_index, chunk in enumerate(line_plan.chunks):
                            generation_text = chunk.text
                            repeated_guard_applied = False
                            terminal_guard_applied = False
                            if (
                                repeated_character_guard
                                and chunk_index == len(line_plan.chunks) - 1
                            ):
                                generation_text = separate_repeated_characters(
                                    generation_text,
                                    language_value,
                                )
                                repeated_guard_applied = generation_text != chunk.text
                            if (
                                terminal_punctuation_guard
                                and chunk_index == len(line_plan.chunks) - 1
                            ):
                                before_terminal = generation_text
                                generation_text = ensure_terminal_punctuation(
                                    generation_text,
                                    language_value,
                                )
                                terminal_guard_applied = generation_text != before_terminal

                            def generate_with_limit(limit: int):
                                return tts.infer(
                                    spk_audio_prompt=profile.audio_path,
                                    text=generation_text,
                                    output_path=None,
                                    lang=language_value,
                                    **resolved_emotion,
                                    verbose=verbose,
                                    duration_factor=float(factor),
                                    do_sample=True,
                                    temperature=0.8,
                                    top_p=0.8,
                                    top_k=30,
                                    num_beams=3,
                                    repetition_penalty=10.0,
                                    length_penalty=0.0,
                                    max_mel_tokens=1500,
                                    max_text_tokens_per_segment=int(limit),
                                    interval_silence=200,
                                    text_normalization=True,
                                    target_duration=native_chunk_durations[chunk_index],
                                    seed=(
                                        dialogue_seed
                                        + offset * 1000
                                        + int(seed_offset)
                                        + chunk_index
                                    ),
                                    diffusion_steps=dialogue_diffusion_steps,
                                    inference_cfg_rate=dialogue_inference_cfg_rate,
                                    cfm_temperature=dialogue_cfm_temperature,
                                )

                            def result_duration_seconds(value):
                                if not isinstance(value, tuple) or len(value) != 2:
                                    return 0.0
                                result_rate, result_raw = value
                                result_tensor = torch.as_tensor(result_raw)
                                if result_tensor.ndim == 1:
                                    samples = result_tensor.shape[0]
                                elif result_tensor.ndim == 2 and result_tensor.shape[-1] == 1:
                                    samples = result_tensor.shape[0]
                                else:
                                    samples = result_tensor.shape[-1]
                                return samples / max(1, int(result_rate))

                            block_token_count = len(
                                tts.tokenizer.encode(
                                    f"<|{str(language_value).lower()}|> {generation_text}",
                                    allowed_special="all",
                                )
                            )
                            result, guard_report = run_with_long_text_guard(
                                generate_with_limit,
                                result_duration_seconds,
                                text=generation_text,
                                language=language_value,
                                token_count=block_token_count,
                                max_tokens=line_plan.max_tokens,
                                duration_factor=factor,
                                check_duration=native_chunk_durations[chunk_index] is None,
                            )
                            guard_report.update(
                                speech_block=chunk_index + 1,
                                seed_offset=int(seed_offset),
                                terminal_punctuation_guard=terminal_guard_applied,
                                repeated_character_guard=repeated_guard_applied,
                            )
                            line_long_text_guard_reports.append(guard_report)
                            if not isinstance(result, tuple) or len(result) != 2:
                                raise RuntimeError("IndexTTS 返回了无法识别的逐句音频。")
                            block_rate, raw = result
                            tensor = torch.as_tensor(raw).detach().cpu()
                            if tensor.ndim == 1:
                                tensor = tensor.unsqueeze(0)
                            elif tensor.ndim == 2 and tensor.shape[-1] == 1:
                                tensor = tensor.transpose(0, 1)
                            elif tensor.ndim != 2:
                                tensor = tensor.reshape(1, -1)
                            tensor = tensor.float()
                            if tensor.numel() and float(tensor.abs().max()) > 2.0:
                                tensor = tensor / 32768.0
                            if rate_value is None:
                                rate_value = int(block_rate)
                            elif rate_value != int(block_rate):
                                raise RuntimeError("逐句停顿块采样率不一致。")
                            waveforms.append(tensor.clamp(-1, 1))
                    assert rate_value is not None
                    combined_line = concatenate_with_pauses(
                        waveforms,
                        rate_value,
                        [chunk.pause_after_ms for chunk in line_plan.chunks],
                        line_plan.chunks[0].pause_before_ms,
                    )
                    save_audio_file(target, combined_line, rate_value)
                    return combined_line.unsqueeze(0), int(rate_value), disabled, guarded

                (waveform_value, rate_value, disabled, guarded), runtime_note = (
                    execute_with_runtime_fallback(infer_once)
                )
                return waveform_value, rate_value, disabled, guarded, runtime_note

            def recorded_infer_line(
                factor: float,
                native_target_seconds: float | None = None,
                seed_offset: int = 0,
                terminal_punctuation_guard: bool = False,
                repeated_character_guard: bool = False,
            ):
                nonlocal task
                try:
                    return infer_line(
                        factor,
                        native_target_seconds,
                        seed_offset,
                        terminal_punctuation_guard,
                        repeated_character_guard,
                    )
                except Exception as exc:
                    detail = str(exc).strip() or type(exc).__name__
                    task = update_task_line(
                        output_dir,
                        task,
                        line.index,
                        status="failed",
                        file=str(target),
                        error=detail,
                    )
                    task = set_task_status(output_dir, task, "failed", error=detail)
                    raise

            used_factor = line.duration_factor
            native_slot = bool(
                fit_slots and line.slot_ms and slot_duration_mode == "native"
            )
            waveform, rate, accel_disabled, cache_guarded, runtime_note = recorded_infer_line(
                used_factor,
                line.slot_ms / 1000.0 if native_slot else None,
            )
            actual_ms = waveform.shape[-1] * 1000 / rate
            regenerated = False
            duration_adjustment = {"mode": "off", "action": "unchanged"}
            if native_slot:
                waveform, duration_adjustment = apply_duration_policy(
                    waveform, rate, line.slot_ms / 1000.0, "exact"
                )
                duration_adjustment["mode"] = "native"
                actual_ms = waveform.shape[-1] * 1000 / rate
                save_audio_file(target, waveform[0], rate)
            elif bool(fit_slots) and line.slot_ms and abs(actual_ms - line.slot_ms) > int(fit_tolerance):
                fitted = fit_duration_factor(used_factor, actual_ms, line.slot_ms)
                if abs(fitted - used_factor) >= 0.02:
                    used_factor = fitted
                    waveform, rate, accel_disabled, cache_guarded, runtime_note = recorded_infer_line(used_factor)
                    actual_ms = waveform.shape[-1] * 1000 / rate
                    regenerated = True
            if bool(fit_slots) and line.slot_ms and slot_duration_mode in {"pad", "exact"}:
                waveform, duration_adjustment = apply_duration_policy(
                    waveform, rate, line.slot_ms / 1000.0, slot_duration_mode
                )
                actual_ms = waveform.shape[-1] * 1000 / rate
                save_audio_file(target, waveform[0], rate)
            if sample_rate is None:
                sample_rate = rate
            elif sample_rate != rate:
                raise gr.Error("逐句音频采样率不一致，无法合并。")
            clips.append(waveform)
            clip_paths.append(target)
            line_report = {
                **line.to_dict(),
                "resolved_text": pronunciation_result.text,
                "emotion_mode": (
                    profile.emotion_mode
                    if line.emotion_mode == "inherit"
                    else line.emotion_mode
                ),
                "emotion_source": emotion_source,
                "line_emotion_mode": line.emotion_mode,
                "line_emotion_text": line.emotion_text,
                "line_emotion_vector": line.emotion_vector,
                "line_emotion_strength": line.emotion_strength,
                "line_emotion_use_random": line.emotion_use_random,
                "actual_duration_ms": round(actual_ms),
                "used_duration_factor": round(used_factor, 4),
                "regenerated_for_slot": regenerated,
                "native_duration": native_slot,
                "gpt_accel_fallback": bool(accel_disabled),
                "gpt_accel_cache_guard": bool(cache_guarded),
                "text_plan": line_plan.to_dict(),
                "long_text_guard": [
                    item
                    for item in line_long_text_guard_reports
                    if item.get("enabled")
                ],
                "duration_adjustment": duration_adjustment,
                "runtime_acceleration_fallback": runtime_note,
                "file": str(target),
            }
            if dialogue_review_enabled:
                progress(
                    ((offset + 0.8) / max(len(lines), 1)),
                    desc=f"ASR 校对第 {offset + 1}/{len(lines)} 条",
                )
                selected_waveform = waveform
                selected_rate = rate
                selected_review = review_line_audio(target, line, language_value) or {}
                asr_attempts = [
                    {
                        "attempt": 1,
                        "seed": dialogue_seed + offset * 1000,
                        "passed": bool(selected_review.get("passed")),
                        "similarity": float(selected_review.get("similarity", 0.0)),
                        "tail_passed": bool(selected_review.get("tail_passed")),
                        "tail_similarity": float(
                            selected_review.get("tail_similarity", 0.0)
                        ),
                        "terminal_punctuation_guard": False,
                        "repeated_character_guard": False,
                        "recognized_text": selected_review.get(
                            "recognized_text", selected_review.get("text", "")
                        ),
                    }
                ]
                selected_seed = dialogue_seed + offset * 1000
                for retry_index in range(1, dialogue_asr_retry_count + 1):
                    if selected_review.get("passed") or selected_review.get("error"):
                        break
                    use_repeat_guard = bool(
                        repeat_guard_available and retry_index >= 2
                    )
                    candidate, candidate_rate, disabled_again, guarded_again, retry_note = (
                        recorded_infer_line(
                            used_factor,
                            line.slot_ms / 1000.0 if native_slot else None,
                            retry_index,
                            terminal_punctuation_guard=(
                                retry_index == 1 or use_repeat_guard
                            ),
                            repeated_character_guard=use_repeat_guard,
                        )
                    )
                    accel_disabled = accel_disabled or disabled_again
                    cache_guarded = cache_guarded or guarded_again
                    runtime_note = "；".join(
                        item for item in (runtime_note, retry_note) if item
                    )
                    if native_slot:
                        candidate, _candidate_adjustment = apply_duration_policy(
                            candidate,
                            candidate_rate,
                            line.slot_ms / 1000.0,
                            "exact",
                        )
                    elif bool(fit_slots) and line.slot_ms and slot_duration_mode in {
                        "pad",
                        "exact",
                    }:
                        candidate, _candidate_adjustment = apply_duration_policy(
                            candidate,
                            candidate_rate,
                            line.slot_ms / 1000.0,
                            slot_duration_mode,
                        )
                    save_audio_file(target, candidate[0], candidate_rate)
                    candidate_review = review_line_audio(target, line, language_value) or {}
                    candidate_seed = (
                        dialogue_seed + offset * 1000 + retry_index
                    )
                    asr_attempts.append(
                        {
                            "attempt": retry_index + 1,
                            "seed": candidate_seed,
                            "passed": bool(candidate_review.get("passed")),
                            "similarity": float(candidate_review.get("similarity", 0.0)),
                            "tail_passed": bool(candidate_review.get("tail_passed")),
                            "tail_similarity": float(
                                candidate_review.get("tail_similarity", 0.0)
                            ),
                            "terminal_punctuation_guard": (
                                retry_index == 1 or use_repeat_guard
                            ),
                            "repeated_character_guard": use_repeat_guard,
                            "recognized_text": candidate_review.get(
                                "recognized_text", candidate_review.get("text", "")
                            ),
                        }
                    )
                    candidate_rank = (
                        bool(candidate_review.get("passed")),
                        bool(candidate_review.get("tail_passed")),
                        float(candidate_review.get("tail_similarity", 0.0)),
                        float(candidate_review.get("similarity", 0.0)),
                    )
                    selected_rank = (
                        bool(selected_review.get("passed")),
                        bool(selected_review.get("tail_passed")),
                        float(selected_review.get("tail_similarity", 0.0)),
                        float(selected_review.get("similarity", 0.0)),
                    )
                    if candidate_rank > selected_rank:
                        selected_waveform = candidate
                        selected_rate = candidate_rate
                        selected_review = candidate_review
                        selected_seed = candidate_seed
                    if candidate_review.get("passed"):
                        selected_waveform = candidate
                        selected_rate = candidate_rate
                        selected_review = candidate_review
                        selected_seed = candidate_seed
                        break
                waveform, rate = selected_waveform, selected_rate
                actual_ms = waveform.shape[-1] * 1000 / rate
                save_audio_file(target, waveform[0], rate)
                line_report["actual_duration_ms"] = round(actual_ms)
                line_report["asr"] = {
                    **selected_review,
                    "selected_seed": selected_seed,
                    "attempt_count": len(asr_attempts),
                    "retry_count": max(0, len(asr_attempts) - 1),
                    "attempts": asr_attempts,
                }
                if sample_rate != rate:
                    raise gr.Error("ASR 重试输出采样率不一致，无法合并。")
                clips[-1] = waveform
            line_report["model_lifecycle"] = apply_memory_policy()
            report_lines.append(line_report)
            task = update_task_line(
                output_dir,
                task,
                line.index,
                status="completed",
                file=str(target),
                report=line_report,
            )
            yield dock_progress(
                offset + 1,
                f"已完成 {offset + 1}/{total_lines}",
                f"角色 {line.role} 已生成，任务进度已保存",
            )

        assert sample_rate is not None
        mixed, placements = compose_timeline(
            clips,
            lines,
            sample_rate,
            timeline_policy,
            int(batch_gap) if script_type == "batch" else 0,
        )
        for line, item, placement, clip_path in zip(lines, report_lines, placements, clip_paths):
            effective_emotion_mode = item.get("emotion_mode", "speaker")
            item.update(line.to_dict())
            item["line_emotion_mode"] = line.emotion_mode
            item["emotion_mode"] = effective_emotion_mode
            item["timeline"] = placement.to_dict()
            task = update_task_line(
                output_dir,
                task,
                line.index,
                status="completed",
                file=str(clip_path),
                report=item,
            )
        processed_mixed, postprocess_report = postprocess_waveform(
            mixed[0],
            sample_rate,
            str(dialogue_postprocess_preset),
            float(dialogue_postprocess_strength),
        )
        mixed = processed_mixed.unsqueeze(0)
        combined = output_dir / f"{run_id}.wav"
        save_audio_file(combined, mixed[0], sample_rate, pcm16=True)
        duration_seconds = mixed.shape[-1] / sample_rate
        performance = finish_runtime_measurement(
            performance_measurement,
            duration_seconds,
        )
        elapsed = float(performance["elapsed_seconds"])
        rewritten_srt_content, subtitle_rewrite_report = rewrite_srt(
            lines,
            report_lines,
            timing_mode=str(subtitle_timing_mode),
            text_mode=str(subtitle_text_mode),
            include_role=bool(subtitle_include_role),
        )
        rewritten_srt_path = session_dir / "rewritten.srt"
        rewritten_srt_path.write_text(rewritten_srt_content, encoding="utf-8-sig")
        asr_results = [item.get("asr") for item in report_lines if item.get("asr")]
        report = {
            "version": DESKTOP_VERSION,
            "script_type": script_type,
            "timeline_policy": timeline_policy,
            "fit_srt_slots": bool(fit_slots),
            "slot_duration_mode": slot_duration_mode,
            "postprocess": postprocess_report,
            "cfm": {
                "seed": dialogue_seed,
                "diffusion_steps": dialogue_diffusion_steps,
                "inference_cfg_rate": dialogue_inference_cfg_rate,
                "temperature": dialogue_cfm_temperature,
            },
            "asr": {
                "enabled": dialogue_review_enabled,
                "backend": str(dialogue_asr_backend),
                "model": str(dialogue_asr_model),
                "device": str(dialogue_asr_device),
                "threshold": dialogue_asr_threshold,
                "maximum_retries": dialogue_asr_retry_count,
                "reviewed": len(asr_results),
                "passed": sum(bool(item.get("passed")) for item in asr_results),
                "failed": sum(not bool(item.get("passed")) for item in asr_results),
            },
            "subtitle_rewrite": subtitle_rewrite_report,
            "sample_rate": sample_rate,
            "duration_ms": round(duration_seconds * 1000),
            "elapsed_seconds": round(elapsed, 3),
            "rtf": performance["rtf"],
            "performance": performance,
            "lines": report_lines,
        }
        report_path = session_dir / "report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        archive = output_dir / f"{run_id}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output_zip:
            output_zip.write(combined, "combined.wav")
            output_zip.write(report_path, "report.json")
            output_zip.write(rewritten_srt_path, "rewritten.srt")
            for clip_path in clip_paths:
                output_zip.write(clip_path, f"lines/{clip_path.name}")
        dialogue_resolved_text = "\n".join(
            f"{item.get('role') or '旁白'}|{item.get('resolved_text') or item.get('text') or ''}"
            for item in report_lines
        )
        history_warning = append_history_best_effort(output_dir, {
            "schema_version": 2,
            "id": uuid.uuid4().hex,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": "dialogue",
            "title": f"{script_type.upper()} 多角色配音 · {len(lines)} 条台词",
            "language": "MULTI",
            "duration_factor": "per-line",
            "emotion_mode": f"{len(lines)} 条 / {len(set(line.role for line in lines))} 角色",
            "text": str(script or ""),
            "resolved_text": dialogue_resolved_text,
            "file": str(combined),
            "attachments": {
                "audio": str(combined),
                "archive": str(archive),
                "subtitle": str(rewritten_srt_path),
                "report": str(report_path),
            },
            "metrics": format_runtime_metrics(performance),
            "performance": performance,
            "duration_ms": round(duration_seconds * 1000),
        })
        task["combined_file"] = str(combined)
        task["archive_file"] = str(archive)
        task["report_file"] = str(report_path)
        task["rewritten_srt_file"] = str(rewritten_srt_path)
        task = set_task_status(output_dir, task, "completed")
        progress(1, desc="多角色配音完成")
        yield (
            str(combined),
            str(archive),
            str(rewritten_srt_path),
            json.dumps(report, ensure_ascii=False, indent=2),
            load_history_best_effort(output_dir),
            gr.update(choices=task_choices(output_dir), value=run_id),
            f"任务 {run_id} 已完成；{format_runtime_metrics(performance)}；"
            "已生成 ASR 校对报告、回写字幕和可编辑时间轴。"
            + (f"；{history_warning}" if history_warning else ""),
            render_timeline_html(lines, report_lines),
            str(combined),
            render_dialogue_dock_progress(
                total_lines,
                total_lines,
                "生成完成",
                f"{total_lines} 条台词已合并，可直接试听或下载",
            ),
        )

    def rebuild_dialogue_timeline_event(
        task_id,
        edited_timeline_rows,
        timeline_policy,
        batch_gap,
        subtitle_timing_mode,
        subtitle_text_mode,
        subtitle_include_role,
    ):
        task_id = str(task_id or "").strip()
        if not task_id:
            raise gr.Error("请先选择一个已完成任务。")
        try:
            task = load_task(output_dir, task_id)
            saved = task.get("settings") or {}
            parser = parse_srt if task.get("script_type") == "srt" else parse_batch_script
            parsed = parser(
                task.get("script", ""),
                saved.get("default_role", "旁白"),
                saved.get("default_language", "ZH"),
            )
            lines = apply_timeline_edits(parsed, edited_timeline_rows or saved.get("timeline_rows"))
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc

        clips, clip_paths, report_lines = [], [], []
        sample_rate = None
        parsed_by_index = {line.index: line for line in parsed}
        changed_audio_lines = []
        for line in lines:
            saved_line = (task.get("lines") or {}).get(str(line.index)) or {}
            saved_report = dict(saved_line.get("report") or {})
            original = parsed_by_index[line.index]
            expected = {
                "role": saved_report.get("role", original.role),
                "language": str(saved_report.get("language", original.language)).upper(),
                "text": saved_report.get("text", original.text),
                "duration_factor": float(
                    saved_report.get("duration_factor", original.duration_factor)
                ),
                "emotion_mode": saved_report.get("emotion_mode", original.emotion_mode),
                "emotion_text": saved_report.get("emotion_text", original.emotion_text),
                "emotion_vector": (
                    tuple(saved_report.get("emotion_vector"))
                    if saved_report.get("emotion_vector") is not None
                    else original.emotion_vector
                ),
                "emotion_strength": float(
                    saved_report.get("emotion_strength", original.emotion_strength)
                ),
                "emotion_use_random": bool(
                    saved_report.get("emotion_use_random", original.emotion_use_random)
                ),
            }
            if (
                line.role != expected["role"]
                or line.language != expected["language"]
                or line.text != expected["text"]
                or abs(line.duration_factor - expected["duration_factor"]) > 1e-9
                or line.emotion_mode != expected["emotion_mode"]
                or line.emotion_text != expected["emotion_text"]
                or line.emotion_vector != expected["emotion_vector"]
                or abs(line.emotion_strength - expected["emotion_strength"]) > 1e-9
                or line.emotion_use_random != expected["emotion_use_random"]
            ):
                changed_audio_lines.append(line.index)
            clip_path = Path(str(saved_line.get("file") or ""))
            if saved_line.get("status") != "completed" or not clip_path.is_file():
                raise gr.Error(f"任务第 {line.index} 条音频缺失，请先继续未完成任务。")
            waveform, rate = load_audio_file(clip_path)
            if sample_rate is None:
                sample_rate = int(rate)
            elif sample_rate != int(rate):
                raise gr.Error("逐句音频采样率不一致，无法重新混音。")
            clips.append(waveform.unsqueeze(0))
            clip_paths.append(clip_path)
            report_lines.append(saved_report or {**line.to_dict()})
        if changed_audio_lines:
            numbers = "、".join(str(item) for item in changed_audio_lines)
            raise gr.Error(
                f"第 {numbers} 条修改了角色、语言、台词、情感或时长系数，旧音频已不匹配。"
                "请先单句重做这些台词，或重新生成全部台词；仅调整开始/结束时间时才可直接重新混音。"
            )
        assert sample_rate is not None
        mixed, placements = compose_timeline(
            clips,
            lines,
            sample_rate,
            str(timeline_policy),
            int(batch_gap) if task.get("script_type") == "batch" else 0,
        )
        for line, report_line, placement, clip_path in zip(lines, report_lines, placements, clip_paths):
            report_line.update(line.to_dict())
            report_line["timeline"] = placement.to_dict()
            report_line["timeline_edited"] = True
            task = update_task_line(
                output_dir,
                task,
                line.index,
                status="completed",
                file=str(clip_path),
                report=report_line,
            )
        processed, postprocess_report = postprocess_waveform(
            mixed[0],
            sample_rate,
            str(saved.get("postprocess_preset", "off")),
            float(saved.get("postprocess_strength", 1.0)),
        )
        session_dir = output_dir / task_id
        combined = output_dir / f"{task_id}_edited.wav"
        save_audio_file(combined, processed, sample_rate, pcm16=True)
        srt_content, subtitle_report = rewrite_srt(
            lines,
            report_lines,
            timing_mode=str(subtitle_timing_mode),
            text_mode=str(subtitle_text_mode),
            include_role=bool(subtitle_include_role),
        )
        srt_path = session_dir / "rewritten_edited.srt"
        srt_path.write_text(srt_content, encoding="utf-8-sig")
        report = {
            "version": DESKTOP_VERSION,
            "task_id": task_id,
            "timeline_edited": True,
            "timeline_policy": str(timeline_policy),
            "postprocess": postprocess_report,
            "sample_rate": sample_rate,
            "duration_ms": round(processed.shape[-1] * 1000 / sample_rate),
            "subtitle_rewrite": subtitle_report,
            "lines": report_lines,
        }
        report_path = session_dir / "report_edited.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        archive = output_dir / f"{task_id}_edited.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output_zip:
            output_zip.write(combined, "combined_edited.wav")
            output_zip.write(srt_path, "rewritten_edited.srt")
            output_zip.write(report_path, "report_edited.json")
            for clip_path in clip_paths:
                output_zip.write(clip_path, f"lines/{clip_path.name}")
        saved.update(
            {
                "timeline_rows": timeline_rows(lines),
                "timeline_policy": str(timeline_policy),
                "batch_gap": int(batch_gap),
                "subtitle_timing_mode": str(subtitle_timing_mode),
                "subtitle_text_mode": str(subtitle_text_mode),
                "subtitle_include_role": bool(subtitle_include_role),
            }
        )
        task["settings"] = saved
        task["combined_file"] = str(combined)
        task["archive_file"] = str(archive)
        task["report_file"] = str(report_path)
        task["rewritten_srt_file"] = str(srt_path)
        task = set_task_status(output_dir, task, "completed")
        dialogue_resolved_text = "\n".join(
            f"{item.get('role') or '旁白'}|{item.get('resolved_text') or item.get('text') or ''}"
            for item in report_lines
        )
        history_warning = append_history_best_effort(output_dir, {
            "schema_version": 2,
            "id": uuid.uuid4().hex,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": "dialogue",
            "title": f"编辑时间轴重新混音 · {len(lines)} 条台词",
            "language": "MULTI",
            "duration_factor": "per-line",
            "emotion_mode": f"{len(lines)} 条 / 时间轴重混",
            "text": str(task.get("script") or ""),
            "resolved_text": dialogue_resolved_text,
            "file": str(combined),
            "attachments": {
                "audio": str(combined),
                "archive": str(archive),
                "subtitle": str(srt_path),
                "report": str(report_path),
            },
            "duration_ms": report["duration_ms"],
            "metrics": "未重新执行 TTS；按编辑后的时间轴重新合并。",
        })
        return (
            str(combined),
            str(archive),
            str(srt_path),
            json.dumps(report, ensure_ascii=False, indent=2),
            load_history_best_effort(output_dir),
            gr.update(choices=task_choices(output_dir), value=task_id),
            f"任务 {task_id} 已按编辑后的时间轴重新混音；未重新执行 TTS。"
            + (f"；{history_warning}" if history_warning else ""),
            render_timeline_html(lines, report_lines),
            str(combined),
            render_dialogue_dock_progress(
                len(lines),
                len(lines),
                "重新混音完成",
                "已按编辑时间轴重新合并，未重复执行 TTS",
            ),
        )

    def queue_json_value(value):
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, dict):
            if "data" in value and isinstance(value.get("data"), list):
                return [queue_json_value(item) for item in value["data"]]
            return {str(key): queue_json_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [queue_json_value(item) for item in value]
        if hasattr(value, "values") and hasattr(value.values, "tolist"):
            return queue_json_value(value.values.tolist())
        if hasattr(value, "item") and callable(value.item):
            try:
                return value.item()
            except (TypeError, ValueError):
                pass
        return value

    def queue_snapshot(selected=None):
        choices = job_queue.choices()
        values = {value for _label, value in choices}
        selected_value = selected if selected in values else (choices[0][1] if choices else None)
        return job_queue.rows(), gr.update(choices=choices, value=selected_value)

    def enqueue_single_event(*inputs):
        values = list(inputs)
        prompt = str(values[0] or "").strip() if values else ""
        source = str(inputs[1] or "").strip() if len(inputs) > 1 else ""
        language = str(inputs[2] or "ZH").strip().upper() if len(inputs) > 2 else "ZH"
        if not prompt:
            raise gr.Error("加入队列前请先选择或上传音色参考。")
        if not source:
            raise gr.Error("加入队列前请输入需要合成的文本。")
        asset_dir = data_dir / "queue_assets" / uuid.uuid4().hex
        try:
            for input_index, filename in ((0, "speaker_reference"), (5, "emotion_reference")):
                if input_index >= len(values) or not values[input_index]:
                    continue
                source_path = Path(str(values[input_index])).resolve()
                if not source_path.is_file():
                    raise ValueError(f"队列参考音频不存在：{source_path}")
                suffix = source_path.suffix.lower() or ".wav"
                asset_dir.mkdir(parents=True, exist_ok=True)
                target_path = asset_dir / f"{filename}{suffix}"
                shutil.copy2(source_path, target_path)
                values[input_index] = str(target_path)
        except (OSError, ValueError) as exc:
            shutil.rmtree(asset_dir, ignore_errors=True)
            raise gr.Error(f"无法保存队列参考音频：{exc}") from exc
        summary = f"{language} · {source.replace(chr(10), ' ')[:80]}"
        try:
            job = job_queue.enqueue(
                "single",
                {"inputs": queue_json_value(values)},
                summary,
            )
        except ValueError as exc:
            shutil.rmtree(asset_dir, ignore_errors=True)
            raise gr.Error(str(exc)) from exc
        rows, selector = queue_snapshot(job["job_id"])
        return rows, selector, f"已加入单句任务 {job['job_id']}；可到“任务队列”统一执行。"

    def enqueue_dialogue_event(*inputs):
        script_type = str(inputs[0] or "batch") if inputs else "batch"
        script = str(inputs[1] or "").strip() if len(inputs) > 1 else ""
        if not script:
            raise gr.Error("加入队列前请先导入或填写台词。")
        try:
            parsed = parse_dialogue(script_type, script, inputs[2], inputs[3])
            apply_timeline_edits(parsed, inputs[4])
        except (IndexError, ValueError) as exc:
            raise gr.Error(str(exc)) from exc
        kind = "srt" if script_type == "srt" else "dialogue"
        summary = f"{len(parsed)} 条 · {parsed[0].text[:70]}"
        try:
            job = job_queue.enqueue(
                kind,
                {"inputs": queue_json_value([*inputs, "", 0])},
                summary,
            )
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        rows, selector = queue_snapshot(job["job_id"])
        label = "SRT" if kind == "srt" else "多角色"
        return rows, selector, f"已加入{label}任务 {job['job_id']}；可到“任务队列”统一执行。"

    def refresh_job_queue_event(selected=None):
        rows, selector = queue_snapshot(selected)
        pending_count = len(job_queue.pending())
        return rows, selector, f"队列已刷新：{pending_count} 个任务等待执行。"

    def cancel_queue_job_event(job_id):
        try:
            job = job_queue.get(str(job_id or ""))
            if job.get("status") == "running":
                raise ValueError("当前运行任务请使用“停止队列执行”；等待中的任务可单独取消。")
            job_queue.cancel(job["job_id"])
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        rows, selector = queue_snapshot(job["job_id"])
        return rows, selector, f"已取消任务 {job['job_id']}。"

    def retry_queue_job_event(job_id):
        try:
            job = job_queue.retry(str(job_id or ""))
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        rows, selector = queue_snapshot(job["job_id"])
        return rows, selector, f"任务 {job['job_id']} 已重新加入等待队列。"

    def run_job_queue_event():
        pending = job_queue.pending()
        if not pending:
            rows, selector = queue_snapshot()
            yield rows, selector, "队列中没有等待执行的任务。", load_history(output_dir)
            return
        total = len(pending)
        active_job_id = ""
        try:
            for position, queued_job in enumerate(pending, 1):
                active_job_id = queued_job["job_id"]
                current = job_queue.get(active_job_id)
                if current.get("status") != "pending":
                    continue
                job_queue.update(active_job_id, "running", error="")
                rows, selector = queue_snapshot(active_job_id)
                yield (
                    rows,
                    selector,
                    f"正在执行 {position}/{total}：{current['summary']}",
                    load_history(output_dir),
                )
                try:
                    final_result = None
                    inputs = list((current.get("payload") or {}).get("inputs") or [])
                    if current.get("kind") == "single":
                        for final_result in generate(*inputs):
                            pass
                        result_path = str(final_result[1] or "") if final_result else ""
                    else:
                        for final_result in generate_dialogue_event(*inputs):
                            pass
                        result_path = str(final_result[0] or "") if final_result else ""
                    latest = job_queue.get(active_job_id)
                    if latest.get("status") == "running":
                        job_queue.update(active_job_id, "completed", result=result_path, error="")
                    message = f"已完成 {position}/{total}：{current['summary']}"
                except GeneratorExit:
                    raise
                except Exception as exc:
                    job_queue.update(active_job_id, "failed", error=str(exc))
                    message = (
                        f"第 {position}/{total} 个任务失败，已记录并继续后续任务：{exc}"
                    )
                rows, selector = queue_snapshot(active_job_id)
                yield rows, selector, message, load_history(output_dir)
                active_job_id = ""
        except GeneratorExit:
            if active_job_id:
                latest = job_queue.get(active_job_id)
                if latest.get("status") == "running":
                    job_queue.update(active_job_id, "cancelled", error="用户停止了队列执行。")
            raise
        finally:
            if active_job_id:
                try:
                    latest = job_queue.get(active_job_id)
                    if latest.get("status") == "running":
                        job_queue.update(active_job_id, "cancelled", error="队列执行已停止。")
                except ValueError:
                    pass

    def refresh_candidate_workspace_event(candidate_files):
        try:
            choices = candidate_workspace.choices(candidate_files)
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        if not choices:
            return (
                gr.update(choices=[], value=None),
                None,
                3,
                "",
                "本次没有 A/B 候选；在高级生成参数中把“追加候选数量”设为 1–3。",
            )
        selected = choices[0][1]
        review = candidate_workspace.review_for(selected) or {}
        return (
            gr.update(choices=choices, value=selected),
            selected,
            int(review.get("rating", 3)),
            str(review.get("note", "")),
            f"已载入 {len(choices)} 个候选；可逐个试听、评分并收藏。",
        )

    def select_candidate_event(candidate_file):
        if not candidate_file:
            return None, 3, "", "请选择一个候选。"
        try:
            review = candidate_workspace.review_for(candidate_file) or {}
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        rating = int(review.get("rating", 3))
        note = str(review.get("note", ""))
        status = f"正在试听 {Path(candidate_file).name}"
        if review:
            status += f"；已保存 {rating} 星评分。"
        return str(candidate_file), rating, note, status

    def save_candidate_review_event(candidate_file, rating, note, favorite=False):
        if not candidate_file:
            raise gr.Error("请先选择一个 A/B 候选。")
        try:
            review = candidate_workspace.save_review(
                candidate_file,
                rating,
                note,
                favorite=bool(favorite),
            )
        except ValueError as exc:
            raise gr.Error(str(exc)) from exc
        if review["favorite_file"]:
            return f"已保存 {review['rating']} 星评分，并收藏到 {review['favorite_file']}。"
        return f"已保存 {review['rating']} 星评分；原候选文件保持不变。"

    def history_empty_detail(message="请从左侧选择一条记录查看详情、试听或下载。"):
        return (
            message,
            None,
            "",
            "",
            "",
            gr.update(value=None, interactive=False),
            gr.update(value=None, interactive=False),
            gr.update(value=None, interactive=False),
            gr.update(value=None, interactive=False),
            "",
        )

    def refresh_history_event(query, kind, language, limit):
        filtered = query_history_items(
            output_dir,
            query=str(query or ""),
            kind=str(kind or "all"),
            language=str(language or "all"),
            limit=int(limit or 50),
        )
        summary = f"显示最近 {len(filtered)} 条；当前历史共 {history_record_count(output_dir)} 条。"
        return history_table_rows(filtered), summary, *history_empty_detail()

    def select_history_event(table_value, event: gr.SelectData):
        if isinstance(table_value, dict):
            rows = list(table_value.get("data") or [])
        elif hasattr(table_value, "values") and hasattr(table_value.values, "tolist"):
            rows = table_value.values.tolist()
        else:
            rows = list(table_value or [])
        index = event.index
        row_position = int(index[0] if isinstance(index, (tuple, list)) else index)
        if row_position < 0 or row_position >= len(rows):
            raise gr.Error("请选择历史列表中的有效记录。")
        record_id = rows[row_position][0] if rows[row_position] else ""
        item = history_item_by_id(output_dir, record_id)
        if item is None:
            raise gr.Error("这条历史记录已变化，请刷新后重试。")

        attachments = item["attachments"]
        attachment_names = {
            "audio": "音频",
            "archive": "逐句打包 ZIP",
            "subtitle": "回写字幕",
            "report": "生成报告",
        }
        available_files = [
            f"{attachment_names.get(name, name)}：`{Path(path).name}`"
            for name, path in attachments.items()
        ]
        duration = item.get("duration_seconds")
        duration_text = f"{float(duration):.2f} 秒" if duration is not None else "未记录"
        detail = (
            f"### {item['title']}\n\n"
            f"**{item['status']}** · {item['status_detail']}  \n"
            f"{item['created_at'] or '时间未记录'} · {item['kind_label']} · {item['language']} · 音频 {duration_text}"
        )
        if available_files:
            detail += "\n\n" + "  \n".join(available_files)
        parameters = {
            "记录编号": item["id"],
            "生成类型": item["kind_label"],
            "语言": item["language"],
            "时长系数": item["duration_factor"],
            "情感": item["emotion_mode"],
            "性能": item["performance"],
            "生成摘要": item["metrics"],
        }
        reveal_target = next(iter(attachments.values()), "")
        return (
            detail,
            attachments.get("audio"),
            item["text"],
            item["resolved_text"],
            json.dumps(parameters, ensure_ascii=False, indent=2, default=str),
            gr.update(value=attachments.get("audio"), interactive=bool(attachments.get("audio"))),
            gr.update(value=attachments.get("archive"), interactive=bool(attachments.get("archive"))),
            gr.update(value=attachments.get("subtitle"), interactive=bool(attachments.get("subtitle"))),
            gr.update(value=attachments.get("report"), interactive=bool(attachments.get("report"))),
            reveal_target,
        )

    theme = gr.themes.Soft(
        primary_hue="pink",
        secondary_hue="blue",
        neutral_hue="slate",
    )
    with gr.Blocks(title=APP_TITLE, theme=theme, css=CSS, js=DESKTOP_JS) as demo:
        gr.HTML(
            f"""
            <section class="t8-header">
              <div class="t8-header-title">
                <span class="t8-eyebrow">INDEXTTS 2.5 · DESKTOP {DESKTOP_VERSION}</span>
                <h1>T8star-Aix · IndexTTS 2.5</h1>
              </div>
              <div class="t8-header-copy">
                <p>多语言、情感可控的本地零样本语音合成</p>
                <p class="t8-credit">整合制作：B站 @T8star-Aix</p>
              </div>
            </section>
"""
        )

        with gr.Row(elem_classes=["t8-desktop-toolbar"]):
            return_launcher_button = gr.Button(
                "返回启动配置",
                variant="secondary",
            )
            open_output_directory_button = gr.Button("打开输出目录")
            open_logs_directory_button = gr.Button("打开日志目录")
            open_data_directory_button = gr.Button("打开用户数据目录")
        gr.Markdown(
            f"当前输出：`{output_dir}`　·　用户数据：`{data_dir}`　·　日志：`{data_dir / 'logs'}`",
            elem_classes=["t8-storage-paths"],
        )

        with gr.Tab("语音生成"):
            with gr.Row(elem_classes=["t8-primary-grid"]):
                with gr.Column(scale=1):
                    gr.Markdown(
                        "**已有角色不用重复上传：** 从音色库选择后会自动填入下方参考音频；"
                        "需要临时音色时仍可上传、拖入或录制。"
                    )
                    with gr.Row():
                        single_voice_select = gr.Dropdown(
                            choices=voice_choices(),
                            value=None,
                            label="使用已保存音色库（免重复上传）",
                            info="选中即载入该角色保存的音色参考；不会覆盖本页情感和生成参数。",
                            scale=3,
                        )
                        refresh_single_voice_button = gr.Button(
                            "刷新音色库",
                            min_width=120,
                            scale=0,
                        )
                    single_voice_status = gr.Markdown(
                        "尚未选择已保存音色；也可以直接使用下方上传/录音。"
                    )
                    prompt_audio = reference_audio(
                        "音色参考音频（音色库自动载入，或手动上传/录音）",
                        "t8-reference-prompt",
                        elem_classes=["t8-prompt-audio"],
                    )
                    reference_quality_summary = gr.HTML(
                        render_reference_quality_summary(),
                        elem_classes=["t8-reference-health"],
                    )
                with gr.Column(scale=2):
                    text = gr.TextArea(
                        label="目标文本",
                        placeholder="请输入需要合成的文本",
                        lines=7,
                    )
                    with gr.Row(elem_classes=["t8-meta-row"]):
                        language = gr.Dropdown(
                            choices=LANGUAGE_CHOICES,
                            value="ZH",
                            label="目标语言",
                            scale=1,
                            min_width=170,
                        )
                        duration_factor = gr.Slider(
                            0.5,
                            2.0,
                            value=1.0,
                            step=0.01,
                            label="官方时长适配倍率（无单位；小于 1 更短，大于 1 更长）",
                            info="控制目标声学长度，不等同于自然语气语速；建议 0.8–1.25，极端值可能拉长或失真",
                            scale=3,
                            min_width=320,
                        )

            with gr.Accordion(
                "参考音频检测与裁剪 · 默认使用安全设置",
                open=False,
                elem_classes=["t8-section"],
            ):
                gr.Markdown(
                    "建议使用 **3–10 秒、单人、无背景音乐、无混响、无削波** 的清晰人声。"
                    "检测会显示静音、响度、削波、估算信噪比和波形；自动裁剪只生成副本，不覆盖原文件。"
                )
                with gr.Row():
                    reference_auto_prepare = gr.Checkbox(
                        value=True,
                        label="自动裁掉首尾静音并选取高信息片段",
                    )
                    reference_maximum_seconds = gr.Slider(
                        3,
                        30,
                        value=15,
                        step=0.5,
                        label="最长保留时长（秒）",
                    )
                    reference_padding_ms = gr.Slider(
                        0,
                        1000,
                        value=150,
                        step=10,
                        label="首尾保留（毫秒）",
                    )
                    inspect_reference_button = gr.Button("检测并应用", variant="primary")
                reference_quality_report = gr.TextArea(
                    label="参考音频质量报告 JSON",
                    lines=10,
                    interactive=False,
                )
                reference_waveform = gr.HTML(
                    '<div class="t8-timeline-empty">检测后显示参考音频波形。</div>'
                )

            with gr.Accordion("完整参数预设（含参考音频）", open=False, elem_classes=["t8-section"]):
                with gr.Row():
                    preset_name = gr.Textbox(
                        label="预设名称", placeholder="例如：温柔旁白", scale=2
                    )
                    preset_select = gr.Dropdown(
                        choices=[""] + list_presets(data_dir),
                        value="",
                        label="已保存预设",
                        scale=2,
                    )
                    save_preset_button = gr.Button("保存/覆盖", variant="primary")
                    load_preset_button = gr.Button("载入")
                    delete_preset_button = gr.Button("删除", variant="stop")
                preset_status = gr.Markdown(
                    "预设会保存当前文本、语言、情感、高级参数以及参考音频，保存在本机用户数据目录。"
                )

            with gr.Accordion(
                "发音与数字处理 · 数字归一化开启，发音词典按需使用",
                open=False,
                elem_classes=["t8-section", "t8-pronunciation-accordion"],
            ):
                with gr.Row(elem_classes=["t8-pronunciation-tip"]):
                    gr.Markdown(
                        "**多音字怎么用？** 在目标文本中写 `＜原文字词|带声调数字的拼音＞`，"
                        "例如 `＜要求|YAO4 QIU2＞`；连续词语应整词标注。"
                    )
                    quick_pronunciation_example_button = gr.Button(
                        "一键填入中文示例", variant="secondary", min_width=190, scale=0
                    )
                gr.Markdown(
                    """
#### 方法一：直接标注当前文本（最简单）

1. 在“目标文本”中找到需要指定读音的字或词。
2. 改写成 `＜原文字词|拼音＞`，实际输入时使用英文半角尖括号 `< >` 和竖线 `|`。
3. 每个汉字对应一个带声调数字的拼音，拼音之间用空格分开，声调用 `1–5` 表示。

**可直接复制的例子：** `小明<要求|YAO4 QIU2>这个题的答案是多少。今天的<行程|XING2 CHENG2>顺利，<银行|YIN2 HANG2>的<行长|HANG2 ZHANG3>去了<重庆|CHONG2 QING4>。`

**连续词语要整词标注：** 官方问题 #792 中，`小明<要|YAO4>求…` 可能仍被词义覆盖成一声；请写成 `小明<要求|YAO4 QIU2>…`。每个汉字必须对应一个拼音音节。

不会手写格式时，使用下面的三个输入框，再点击“把标注插入目标文本”。
                    """
                )
                with gr.Row():
                    annotation_term = gr.Textbox(label="需要标注的文字", placeholder="例如：行")
                    annotation_reading = gr.Textbox(label="指定读音", placeholder="例如：XING2")
                    annotation_language = gr.Dropdown(
                        choices=LANGUAGE_CHOICES[:3], value="ZH", label="标注语言"
                    )
                    insert_annotation_button = gr.Button("把标注插入目标文本", variant="primary")
                gr.Markdown(
                    """
#### 方法二：保存为发音词典（同一词反复使用时）

使用下方编辑器添加词条，**语言必须从下拉列表选择**。点击“添加/更新到表格”后还要点击“保存词典”，重启软件后才会继续保留。生成时会自动把匹配词语转换成精确标注；长词优先，手工 `<文字|读音>` 标注优先。

**中英日可直接照抄的格式：**

| 语言 | 文字/词语 | 读音写法 | 说明 |
|---|---|---|---|
| `ZH` | `银行` | `YIN2 HANG2` | 每个汉字对应一个拼音，必须带 `1–5` 声调数字 |
| `EN` | `minute` | `M IH1 . N AH0 T` | 使用 CMU 音素，音节之间可用英文句点分隔 |
| `JA` | `上手` | `じょうず` | 使用平假名或片假名 |

`ES / AR` 暂无专用音素校验，读音会原样传给 IndexTTS 2.5。表格是只读预览，修改时先从“已有词条”选择，再使用带语言下拉框的编辑器。
                    """
                )
                initial_dictionary_rows = load_pronunciation_rows(data_dir)
                with gr.Group(elem_classes=["t8-dictionary-editor"]):
                    dictionary_entry_select = gr.Dropdown(
                        choices=pronunciation_entry_choices(initial_dictionary_rows),
                        value=None,
                        label="已有词条（选择后载入编辑器）",
                        info="不选择时会新增；选择后会更新该词条。",
                    )
                    with gr.Row():
                        dictionary_entry_term = gr.Textbox(
                            label="文字/词语",
                            placeholder="例如：银行 / minute / 上手",
                            scale=3,
                        )
                        dictionary_entry_language = gr.Dropdown(
                            choices=LANGUAGE_CHOICES,
                            value="ZH",
                            label="语言（下拉选择）",
                            allow_custom_value=False,
                            scale=1,
                        )
                        dictionary_entry_reading = gr.Textbox(
                            label="读音",
                            placeholder="例如：YIN2 HANG2",
                            scale=4,
                        )
                    with gr.Row():
                        dictionary_entry_enabled = gr.Checkbox(value=True, label="启用词条")
                        dictionary_entry_case = gr.Checkbox(
                            value=True,
                            label="区分大小写",
                            info="主要用于英文；中文和日文通常保持开启即可。",
                        )
                        upsert_dictionary_entry_button = gr.Button(
                            "添加/更新到表格",
                            variant="primary",
                        )
                        clear_dictionary_editor_button = gr.Button("清空，新增另一条")
                        delete_dictionary_entry_button = gr.Button("删除所选词条", variant="stop")
                dictionary_table = gr.Dataframe(
                    headers=DICTIONARY_HEADERS,
                    value=initial_dictionary_rows,
                    datatype=["str", "str", "str", "bool", "bool"],
                    type="array",
                    col_count=(5, "fixed"),
                    interactive=False,
                    wrap=True,
                    column_widths=["25%", "10%", "35%", "10%", "15%"],
                    show_row_numbers=True,
                    show_search="search",
                    label="持久发音词典预览（请使用上方编辑器增删改）",
                )
                with gr.Row():
                    save_dictionary_button = gr.Button("保存词典", variant="primary")
                    load_examples_button = gr.Button("载入中英日示例词典")
                    import_dictionary_file = gr.File(
                        label="导入 YAML/JSON", file_types=[".yaml", ".yml", ".json"], type="filepath"
                    )
                    import_dictionary_button = gr.Button("导入")
                    export_dictionary_button = gr.Button("导出")
                    exported_dictionary_file = gr.File(label="导出的词典", interactive=False)
                with gr.Row():
                    dictionary_search = gr.Textbox(label="搜索词典", placeholder="输入文字或读音")
                    dictionary_search_button = gr.Button("搜索")
                    pronunciation_strict = gr.Checkbox(
                        value=True,
                        label="严格校验",
                        info="发现无效拼音、CMU 音素或日语假名时阻止生成",
                    )
                dictionary_search_result = gr.Markdown("输入关键词可搜索当前表格。")
                with gr.Row():
                    pronunciation_preview_button = gr.Button("预览最终发音文本")
                    pronunciation_preview = gr.TextArea(
                        label="实际送入模型的文本", lines=5, interactive=False
                    )
                pronunciation_report = gr.Markdown(
                    dictionary_status(parse_rows(load_pronunciation_rows(data_dir)))
                )

            with gr.Accordion(
                "情感与声音表现 · 默认跟随音色",
                open=False,
                elem_classes=["t8-section", "t8-emotion-section"],
            ):
                if not qwen_emotion_available:
                    gr.Markdown(
                        "当前显卡显存低于 10GB：已自动使用低显存模式并暂不加载 QwenEmotion。"
                        "音色跟随、情感参考音频和八维情感向量仍可正常使用。"
                    )
                emotion_mode = gr.Radio(
                    choices=EMOTION_MODES if qwen_emotion_available else EMOTION_MODES[:3],
                    value=EMOTION_MODES[0],
                    type="index",
                    label="控制方式",
                )
                with gr.Group(visible=False) as emotion_audio_group:
                    emotion_audio = gr.Audio(label="情感参考音频", type="filepath")
                with gr.Group(visible=False) as emotion_vector_group:
                    with gr.Row():
                        vector_controls = [
                            gr.Slider(0, 1, value=0, step=0.05, label=label)
                            for label in EMOTION_LABELS
                        ]
                    random_emotion = gr.Checkbox(label="情感随机采样", value=False)
                with gr.Group(visible=False) as emotion_text_group:
                    emotion_text = gr.Textbox(
                        label="情感描述",
                        placeholder="例如：克制着激动、危险正在逼近；留空则分析目标文本",
                    )
                with gr.Group(visible=False) as emotion_weight_group:
                    emotion_weight = gr.Slider(0, 1, value=0.65, step=0.01, label="情感权重")

            with gr.Accordion(
                "高级生成参数 · 默认设置可直接使用",
                open=False,
                elem_classes=["t8-section"],
            ):
                stream_preview = gr.Checkbox(
                    value=True,
                    label="边生成边试听",
                    info="关闭或原生目标时长模式可实时返回；停止按钮会取消当前任务",
                )
                with gr.Row():
                    do_sample = gr.Checkbox(value=True, label="随机采样")
                    temperature = gr.Slider(0.1, 2, value=0.8, step=0.1, label="Temperature")
                    top_p = gr.Slider(0, 1, value=0.8, step=0.01, label="Top P")
                with gr.Row():
                    top_k = gr.Slider(0, 100, value=30, step=1, label="Top K（0 表示关闭）")
                    num_beams = gr.Slider(1, 10, value=3, step=1, label="Beam 数量")
                    repetition_penalty = gr.Slider(0.1, 20, value=10, step=0.1, label="重复惩罚")
                    length_penalty = gr.Slider(-2, 2, value=0, step=0.05, label="长度惩罚")
                with gr.Row():
                    max_mel_tokens = gr.Slider(
                        50,
                        int(tts.cfg.gpt.max_mel_tokens),
                        value=1500,
                        step=10,
                        label="最大语音 Token",
                    )
                    seed = gr.Number(
                        value=0,
                        minimum=0,
                        maximum=4294967295,
                        precision=0,
                        label="随机种子",
                        info="固定后同一组参数可复现；每个外部分段会自动递增",
                    )
                with gr.Row():
                    diffusion_steps = gr.Slider(
                        5, 100, value=25, step=1,
                        label="CFM 扩散步数",
                        info="官方默认 25；更高通常更稳定但更慢，旁白可试 40–50",
                    )
                    inference_cfg_rate = gr.Slider(
                        0, 1.5, value=0.7, step=0.05,
                        label="CFM 引导强度",
                        info="提高后更贴近参考音色/音高，过高可能过度平滑",
                    )
                    cfm_temperature = gr.Slider(
                        0.1, 1.5, value=1.0, step=0.05,
                        label="CFM 温度",
                        info="降低可减少抖动；稳定旁白可试 0.8",
                    )
                with gr.Row():
                    segmentation_mode = gr.Dropdown(
                        choices=[("按语言自动（推荐）", "auto"), ("手动指定", "custom")],
                        value="auto",
                        label="长文本分段模式",
                        info="自动：EN/ES 60、AR 80、JA 100、ZH 120 Token",
                    )
                    max_text_tokens = gr.Slider(
                        20,
                        int(tts.cfg.gpt.max_text_tokens),
                        value=120,
                        step=10,
                        label="每段最大文本 Token",
                        info="长文本按标点和 Token 切分；非中日韩等语言的大值会自动限制到安全预算",
                    )
                    segment_silence_ms = gr.Slider(
                        0, 3000, value=200, step=10, label="段间静音（毫秒）"
                    )
                    text_normalization = gr.Checkbox(
                        value=True,
                        label="文本归一化（数字/日期）",
                        info="处理数字、日期和常见符号；精确发音标注仍会保留",
                    )
                gr.Markdown(text_normalization_notice)
                gr.Markdown(
                    "**停顿写法：** 文本中可直接插入 `<pause=0.5>`（秒）或 `<pause=500ms>`；"
                    "显式停顿在所有预设下都有效。标点预设会真实拆分语音块并插入静音。"
                )
                gr.Markdown(
                    "**跨段语速保护（自动）**：长文本至少形成 3 个有效分段后，"
                    "以前两段及后续稳定段的中位语速为基线；只有某段突然降到基线 45% 以下"
                    "才会单独重做该段，而且新结果明显更接近基线时才替换。普通情绪放慢、"
                    "短句和原生目标时长模式不会被强行拉速；详情写入生成报告。"
                )
                with gr.Row():
                    pause_preset = gr.Dropdown(
                        choices=[
                            ("关闭（仅显式停顿）", "off"),
                            ("自然", "natural"),
                            ("有声书/旁白", "narration"),
                            ("对话", "dialogue"),
                            ("自定义", "custom"),
                        ],
                        value="off",
                        label="标点停顿预设",
                    )
                    comma_pause_ms = gr.Slider(0, 5000, value=100, step=10, label="逗号停顿（毫秒）")
                    sentence_pause_ms = gr.Slider(0, 5000, value=300, step=10, label="句末停顿（毫秒）")
                    paragraph_pause_ms = gr.Slider(0, 5000, value=600, step=10, label="段落停顿（毫秒）")
                with gr.Row():
                    target_duration_mode = gr.Dropdown(
                        choices=[
                            ("关闭", "off"),
                            ("原生单次适配（推荐/实验）", "native"),
                            ("自然适配（不裁剪）", "natural"),
                            ("严格槽位（不足补静音，超长保留）", "pad"),
                            ("强制精确（补静音或裁剪）", "exact"),
                        ],
                        value="off",
                        label="目标时长模式",
                    )
                    target_duration_seconds = gr.Number(
                        value=0.0,
                        minimum=0.0,
                        maximum=3600.0,
                        step=0.1,
                        label="目标时长（秒）",
                        info="启用目标时长模式后填写 0.1–3600 秒",
                    )
                    postprocess_preset = gr.Dropdown(
                        choices=[
                            ("关闭", "off"),
                            ("人声清晰", "voice_clarity"),
                            ("清晰旁白", "clear_narration"),
                            ("去刺耳", "deharsh"),
                            ("温暖", "warm"),
                            ("仅峰值归一化", "normalize"),
                        ],
                        value="off",
                        label="可选音频后处理",
                    )
                    postprocess_strength = gr.Slider(0, 1, value=1.0, step=0.05, label="后处理强度")
                with gr.Row():
                    quality_retry_count = gr.Slider(
                        0,
                        3,
                        value=0,
                        step=1,
                        label="追加候选数量",
                        info="0=单次；1–3 会更换 seed 生成并保留候选。ASR 可用时结合台词相似度选优，否则按音频质量选优",
                    )
                    quality_asr_backend = gr.Dropdown(
                        choices=list(ASR_BACKENDS), value="auto", label="质检 ASR 后端"
                    )
                    quality_asr_model = gr.Dropdown(
                        choices=list(ASR_MODELS), value="base", label="质检 ASR 模型"
                    )
                    quality_asr_device = gr.Dropdown(
                        choices=["auto", "cuda", "cpu"], value="auto", label="质检 ASR 设备"
                    )
                    quality_threshold = gr.Slider(
                        0,
                        1,
                        value=0.82,
                        step=0.01,
                        label="质检通过阈值",
                    )
                with gr.Row():
                    segment_preview_button = gr.Button("生成前预检长文本", variant="secondary")
                    apply_preflight_text_button = gr.Button("将预检文本应用到正文")
                segment_preflight_text = gr.TextArea(
                    label="实际归一化文本（可编辑后应用到正文）",
                    lines=5,
                    interactive=True,
                    placeholder="点击“生成前预检长文本”后显示数字、日期、发音词典处理结果",
                )
                segment_preview_table = gr.Dataframe(
                    headers=[
                        "段号", "语音块", "Token 数", "预计时长(s)", "风险",
                        "段前停顿ms", "段后停顿ms", "分段文本",
                    ],
                    datatype=["number", "number", "number", "number", "str", "number", "number", "str"],
                    interactive=False,
                    wrap=True,
                    label="Token / 预计时长 / 风险预检",
                )
                segment_preview_status = gr.Markdown("生成前可检查实际文本、分段、预计时长和风险。")

            with gr.Row(elem_classes=["t8-action-dock", "t8-single-action-dock"]):
                gr.Markdown("**语音生成**　确认音色与文本后即可开始；任务运行时可随时停止。")
                generate_button = gr.Button(
                    "生成语音",
                    variant="primary",
                    elem_classes=["t8-generate"],
                    min_width=210,
                    scale=0,
                )
                enqueue_single_button = gr.Button(
                    "加入队列",
                    variant="secondary",
                    min_width=110,
                    scale=0,
                )
                single_dock_download = gr.DownloadButton(
                    "下载最近结果",
                    value=None,
                    variant="secondary",
                    elem_classes=["t8-download"],
                    min_width=150,
                    scale=0,
                    interactive=False,
                )
                stop_button = gr.Button(
                    "停止语音任务",
                    variant="stop",
                    elem_classes=["t8-stop"],
                    min_width=132,
                    scale=0,
                )
            stream_audio = BundledStreamingAudio(
                label="流式试听",
                streaming=True,
                autoplay=True,
                type="numpy",
                format="wav",
                show_download_button=False,
            )
            with gr.Row(equal_height=True):
                output_audio = gr.Audio(
                    label="最终生成结果",
                    type="filepath",
                    show_download_button=True,
                    scale=8,
                )
                single_result_download = gr.DownloadButton(
                    "下载最终音频 WAV",
                    value=None,
                    variant="primary",
                    min_width=190,
                    scale=2,
                    interactive=False,
                )
            with gr.Accordion("声音 A/B 候选试听、评分与收藏 · 生成后按需展开", open=False):
                gr.Markdown(
                    "在高级生成参数中把“追加候选数量”设为 1–3 后，系统会保留所有候选并自动选优。"
                    "这里可逐个试听，记录 1–5 星主观评分；收藏会复制到用户数据目录，避免后续清理丢失。"
                )
                candidate_audio_files = gr.Files(
                    label="全部候选音频",
                    file_types=["audio"],
                    interactive=False,
                )
                with gr.Row():
                    candidate_ab_select = gr.Dropdown(label="选择候选 A / B / C / D")
                    candidate_ab_rating = gr.Slider(
                        1, 5, value=3, step=1, label="主观评分（星）"
                    )
                candidate_ab_audio = gr.Audio(
                    label="当前候选试听",
                    type="filepath",
                    show_download_button=True,
                )
                candidate_ab_note = gr.Textbox(
                    label="评分备注",
                    placeholder="例如：A 更像原音色，B 情绪更自然",
                )
                with gr.Row():
                    save_candidate_review_button = gr.Button("保存评分")
                    favorite_candidate_button = gr.Button("保存评分并收藏音频", variant="primary")
                candidate_ab_status = gr.Markdown("生成候选后会自动载入这里。")
            with gr.Accordion("跨段语速审计与内部单段重做 · 生成后按需展开", open=False):
                gr.Markdown(
                    "生成多段长文本后，这里按真实音频时长显示每个内部段的语速。"
                    "可分别试听自动判断前的原始段、自动重试候选和当前采用段；"
                    "手动重做只运行选中内部段，然后自动重新合并最终音频。"
                )
                segment_rate_chart = gr.HTML(render_segment_rate_html([]))
                segment_rate_table = gr.Dataframe(
                    headers=SEGMENT_RATE_HEADERS,
                    datatype=[
                        "number",
                        "number",
                        "str",
                        "number",
                        "number",
                        "number",
                        "number",
                        "str",
                        "str",
                        "str",
                        "str",
                    ],
                    interactive=False,
                    wrap=True,
                    label="内部文本分段语速报告",
                )
                segment_manifest_state = gr.Textbox(visible=False)
                with gr.Row():
                    segment_rate_select = gr.Dropdown(
                        choices=[],
                        label="选择内部段",
                        info="优先自动选中异常段；没有异常时也可试听或主动重做任意段。",
                        scale=6,
                    )
                    redo_internal_segment_button = gr.Button(
                        "单独重做该内部段并合入",
                        variant="primary",
                        scale=3,
                    )
                with gr.Row():
                    segment_original_audio = gr.Audio(
                        label="原始段试听",
                        type="filepath",
                        show_download_button=True,
                    )
                    segment_retry_audio = gr.Audio(
                        label="自动重试候选试听（未触发时为空）",
                        type="filepath",
                        show_download_button=True,
                    )
                    segment_selected_audio = gr.Audio(
                        label="当前采用段试听",
                        type="filepath",
                        show_download_button=True,
                    )
                segment_rate_status = gr.Markdown("尚未生成可审计的多段长文本。")
            generation_performance = gr.Markdown(
                "尚未生成。RTF=生成耗时÷音频时长；小于 1 表示生成速度快于实时。"
                "峰值显存为本次生成期间 PyTorch 实际分配峰值，缓存峰值是 CUDA 保留内存。"
            )
            with gr.Accordion("ASR 自动校对当前结果", open=False):
                gr.Markdown(
                    "默认优先使用本地 Confucius4-R2T2 识别最终音频；组件不可用、阿拉伯语或识别服务故障时安全回退 Whisper。"
                    "需要词级时间戳时请直接选择 Whisper。中文/日文显示 CER，英文/西语/阿语显示 WER。"
                    "校对会统一简繁体、数字和标点，并输出差异明细及词级时间戳；"
                    "音频直接以内存波形送入 ASR，不依赖系统 FFmpeg。首次使用所选模型时会下载权重，"
                    "并保存在启动器用户数据目录的 `asr_models` 文件夹。"
                )
                with gr.Row():
                    single_asr_backend = gr.Dropdown(choices=list(ASR_BACKENDS), value="auto", label="ASR 后端")
                    single_asr_model = gr.Dropdown(choices=list(ASR_MODELS), value="base", label="ASR 模型")
                    single_asr_device = gr.Dropdown(choices=["auto", "cuda", "cpu"], value="auto", label="ASR 设备")
                    single_asr_language = gr.Dropdown(
                        choices=[("自动检测", "AUTO"), *LANGUAGE_CHOICES],
                        value="AUTO",
                        label="ASR 语言",
                    )
                    single_asr_threshold = gr.Slider(0, 1, value=0.82, step=0.01, label="通过阈值")
                single_asr_button = gr.Button("校对当前生成结果", variant="primary")
                single_asr_text = gr.TextArea(label="ASR 识别文本", lines=3, interactive=False)
                single_asr_status = gr.Markdown("尚未执行 ASR 校对。")
                single_asr_diff = gr.Markdown("差异明细会显示在这里。")
                single_asr_report = gr.TextArea(label="ASR 校对报告 JSON", lines=8, interactive=False)
                single_asr_waveform = gr.HTML(
                    '<div class="t8-timeline-empty">校对后显示音频波形和逐字时间标记。</div>'
                )

        with gr.Tab("实时字幕"):
            gr.HTML(CONFUCIUS_LIVE_HTML, container=False)

        with gr.Tab("角色音色库"):
            gr.Markdown(
                "把每个角色的音色与独立情感保存一次，批量台词和 SRT 会按角色名自动匹配。"
                "音色库 2.0 支持标签、收藏、备注、保存时质量评分和便携音色包；"
                "音色和情感参考音频都会复制到 Electron 用户数据目录，原文件移动后仍可使用。"
            )
            gr.Markdown(
                "**添加多个角色：** 点击“新建角色” → 填写不同名称并上传参考音频 → 保存；逐个添加即可。"
                "只有修改或改名已有角色时，才勾选“更新所选角色”。"
            )
            with gr.Row():
                with gr.Column():
                    voice_name = gr.Textbox(label="角色名称", placeholder="例如：旁白、小明、店长")
                    voice_audio = reference_audio("角色音色参考", "t8-reference-voice")
                    voice_language = gr.Dropdown(choices=LANGUAGE_CHOICES, value="ZH", label="默认语言")
                    voice_emotion_mode = gr.Radio(
                        choices=EMOTION_MODES,
                        value=EMOTION_MODES[0],
                        type="index",
                        label="该角色默认情感模式",
                        info="每个角色独立保存；不会把多个角色的情感数值混成一个情绪。",
                    )
                    with gr.Group(visible=False) as voice_emotion_audio_group:
                        voice_emotion_audio = reference_audio("该角色情感参考音频", "t8-reference-emotion")
                    with gr.Group(visible=False) as voice_emotion_vector_group:
                        with gr.Row():
                            voice_vector_controls = [
                                gr.Slider(0, 1, value=0, step=0.05, label=f"角色{label}")
                                for label in EMOTION_LABELS
                            ]
                        voice_random_emotion = gr.Checkbox(
                            label="该角色使用随机情感原型",
                            value=False,
                        )
                    with gr.Group(visible=False) as voice_emotion_text_group:
                        voice_emotion_text = gr.Textbox(
                            label="该角色默认情感描述",
                            placeholder="例如：克制而紧张；留空时分析每句台词",
                        )
                    with gr.Group(visible=False) as voice_emotion_strength_group:
                        voice_emotion_strength = gr.Slider(
                            0,
                            1,
                            value=0.65,
                            step=0.01,
                            label="该角色情感强度",
                        )
                    voice_dictionary = gr.TextArea(
                        label="角色专属发音词典（可选）",
                        placeholder="每行：文字|读音|语言，例如 行长|HANG2 ZHANG3|ZH",
                        lines=4,
                    )
                    with gr.Row():
                        voice_tags = gr.Textbox(
                            label="标签（逗号分隔）",
                            placeholder="例如：女声、旁白、温柔、日语",
                        )
                        voice_favorite = gr.Checkbox(value=False, label="收藏音色")
                    voice_notes = gr.TextArea(
                        label="备注（可搜索）",
                        placeholder="例如：纪录片旁白；适合平静情绪；录制于安静环境",
                        lines=2,
                    )
                    save_voice_button = gr.Button("保存角色音色", variant="primary")
                with gr.Column():
                    delete_voice_select = gr.Dropdown(
                        choices=voice_choices(),
                        label="选择已有角色",
                        info="载入后可试听或另存；修改或改名原角色需主动勾选下方更新选项。",
                    )
                    with gr.Row():
                        new_voice_button = gr.Button("＋ 新建角色")
                        load_voice_button = gr.Button("载入 / 试听 / 编辑")
                    voice_update_selected = gr.Checkbox(
                        value=False,
                        label="更新所选角色（允许改名）",
                        info="新增角色保持不勾选；勾选后保存会更新所选角色。",
                    )
                    delete_voice_button = gr.Button("删除角色音色", variant="stop")
                    with gr.Row():
                        voice_search = gr.Textbox(
                            label="搜索名称/标签/备注", placeholder="输入关键词"
                        )
                        voice_tag_filter = gr.Textbox(
                            label="必须包含标签", placeholder="多个标签用逗号分隔"
                        )
                    voice_favorites_only = gr.Checkbox(
                        value=False, label="只显示收藏"
                    )
                    filter_voice_button = gr.Button("筛选音色库")
                    with gr.Accordion("音色包导入 / 导出（桌面与 ComfyUI 共用）", open=False):
                        voice_bundle_import = gr.File(
                            label="导入 .t8voice.zip",
                            file_types=[".zip"],
                            type="filepath",
                        )
                        voice_import_conflict = gr.Dropdown(
                            choices=[
                                ("同名自动改名", "rename"),
                                ("同名覆盖", "replace"),
                                ("同名跳过", "skip"),
                            ],
                            value="rename",
                            label="同名音色处理",
                        )
                        with gr.Row():
                            import_voice_bundle_button = gr.Button("导入音色包")
                            export_all_voices = gr.Checkbox(value=True, label="导出全部音色")
                            export_voice_bundle_button = gr.Button("导出音色包")
                        voice_bundle_download = gr.File(
                            label="音色包下载", interactive=False
                        )
                    voice_status = gr.Markdown("尚未操作。DeepSpeed 等可选依赖与音色库无关。")
            voice_table = gr.Dataframe(
                headers=[
                    "收藏",
                    "角色",
                    "标签",
                    "语言",
                    "参考质量",
                    "独立情感设置",
                    "备注",
                    "本地音色音频",
                ],
                value=voice_rows(),
                interactive=False,
                wrap=True,
            )

        with gr.Tab("多角色 / 批量台词 / SRT"):
            gr.Markdown("### ① 导入脚本　→　② 解析检查　→　③ 生成与下载")
            with gr.Accordion("格式说明与真实示例 · 新手需要时展开", open=False):
                gr.Markdown(
                    "**可选语言：** 中文 `ZH`、英语 `EN`、日语 `JA`、西班牙语 `ES`、阿拉伯语 `AR`。  \n"
                    "**批量格式：** `角色|台词|语言|时长系数|逐句情感`，最后一列可省略；也支持 JSON 数组。"
                    "时长系数是官方的 **0.5–2.0 无单位时长适配倍率**：`0.8` 更快、`1.0` 原速、`1.2` 更慢；"
                    "它不是秒数，也不等同于自然的语气语速，幅度过大可能拉长或失真。  \n"
                    "**同一角色逐句情感：** `text:生气、激动` 或 `vector:喜,怒,哀,惧,厌恶,低落,惊喜,平静`；"
                    "留空继承角色音色库的默认情感。  \n"
                    "**SRT 角色写法：** `[小明] 台词`；逐句情感写成 `[小明|emotion=text:生气、激动] 台词`。"
                    "没有角色标记时使用默认角色；"
                    "SRT 全文使用下方“默认语言”，混合语言请改用批量格式。"
                )
                gr.Markdown(
                    """
**批量台词示例**（角色名要与“角色音色库”中已保存的名称一致）：

```text
旁白|先用平静语气介绍。|ZH|1.0|text:平静、从容
旁白|同一个角色突然非常生气！|ZH|1.0|vector:0,0.8,0,0,0,0,0,0
旁白|这一句留空，恢复角色默认情感。|ZH|1.0
旁白|This is a real English example.|EN|1.0|text:平静、自然
```

**SRT 示例**（时间码本身是 `时:分:秒,毫秒`，不是时长系数）：

```srt
1
00:00:00,000 --> 00:00:03,000
[旁白|emotion=text:平静、从容] 欢迎使用 IndexTTS 2.5。

2
00:00:03,200 --> 00:00:06,000
[旁白|emotion=vector:0,0.8,0,0,0,0,0,0] 同一个角色现在变得生气。
```
                    """
                )
                with gr.Row():
                    load_batch_example_button = gr.Button("载入批量真实示例")
                    load_srt_example_button = gr.Button("载入 SRT 真实示例")
            with gr.Row():
                dialogue_file = gr.File(label="导入 SRT / TXT / JSON", file_types=[".srt", ".txt", ".json"], type="filepath")
                import_dialogue_button = gr.Button("读取文件")
                dialogue_type = gr.Dropdown(choices=["batch", "srt"], value="batch", label="脚本格式")
                dialogue_default_role = gr.Dropdown(
                    choices=voice_choices(),
                    value=voice_choices()[0] if voice_choices() else None,
                    allow_custom_value=True,
                    label="默认角色",
                )
                dialogue_default_language = gr.Dropdown(choices=LANGUAGE_CHOICES, value="ZH", label="默认语言")
            dialogue_script = gr.TextArea(
                label="批量台词或 SRT 内容",
                lines=8,
                value=SAMPLE_BATCH_SCRIPT,
            )
            with gr.Accordion(
                "时间与 SRT 适配 · 普通批量默认顺延、间隔 200ms",
                open=False,
                elem_classes=["t8-timing-guide"],
            ):
                with gr.Row():
                    timeline_policy = gr.Radio(
                        choices=[("顺延，避免重叠", "shift"), ("保留 SRT 起点并混音", "overlay")],
                        value="shift",
                        label="时间冲突策略（上一句超时怎么办）",
                    )
                    fit_srt_slots = gr.Checkbox(
                        value=False,
                        label="按 SRT 开始/结束时间匹配语音",
                        info="仅 SRT 生效；普通批量台词请关闭",
                    )
                    slot_duration_mode = gr.Dropdown(
                        choices=[
                            ("不足补静音，超长保留（推荐，不丢字）", "pad"),
                            ("自然适配（不裁剪）", "natural"),
                            ("原生单次适配（可能裁掉句尾）", "native"),
                            ("强制精确：补静音或裁剪", "exact"),
                        ],
                        value="pad",
                        label="SRT 时长处理方式",
                    )
                    fit_tolerance_ms = gr.Slider(
                        0,
                        2000,
                        value=180,
                        step=10,
                        label="触发二次适配的误差（毫秒）",
                        info="原生单次适配不使用此值",
                    )
                    batch_gap_ms = gr.Slider(
                        0,
                        5000,
                        value=200,
                        step=10,
                        label="普通批量台词句间静音（毫秒）",
                        info="只对 batch 生效；SRT 使用自身时间码",
                    )
                timeline_settings_summary = gr.Markdown(
                    describe_dialogue_timing_settings("batch", "shift", False, "pad", 180, 200),
                    elem_classes=["t8-timing-summary"],
                )
                gr.Markdown(
                    """
**真实例子：** SRT 给某句的时间是 `00:00:00,000 → 00:00:02,000`，也就是必须放进 **2 秒槽位**；模型第一次生成了 **2.3 秒**。

| 处理方式 | 这句最终会怎样 |
| --- | --- |
| 不足补静音，超长保留（推荐） | 短了补到 2 秒；长了完整保留，保证不丢字 |
| 自然适配 | 超过允许误差时调语速重做，但不裁剪，可能仍略长于 2 秒 |
| 原生单次适配 | 生成时直接指定 2 秒，最后仍会补齐或裁到 2 秒，过短槽位可能丢句尾 |
| 强制精确 | 短了补静音，长了裁到 2 秒；槽位过短可能裁掉句尾 |

**不知道怎么选时：**

- 普通批量对白：关闭 SRT 时长适配，选择“顺延”，句间静音设为 `200～500 ms`。
- 普通 SRT 配音：开启 SRT 时长适配，选择“原生单次适配”，冲突策略选择“顺延”。
- 必须严格卡视频时间：选择“强制精确”，生成后检查句尾是否被裁掉。
- 只有确实需要两个人同时说话时，才选择“保留 SRT 起点并混音”。
                    """
                )
            with gr.Accordion("批量分段、停顿与后处理", open=False):
                gr.Markdown(
                    "每条台词支持 `<pause=0.5>` / `<pause=500ms>`；自动分段会针对英语和西语使用更稳妥的 60 Token 上限。"
                )
                with gr.Row():
                    dialogue_segmentation_mode = gr.Dropdown(
                        choices=[("按语言自动（推荐）", "auto"), ("手动指定", "custom")],
                        value="auto",
                        label="分段模式",
                    )
                    dialogue_max_text_tokens = gr.Slider(20, 300, value=120, step=5, label="手动每段 Token")
                    dialogue_pause_preset = gr.Dropdown(
                        choices=[("关闭", "off"), ("自然", "natural"), ("旁白", "narration"), ("对话", "dialogue"), ("自定义", "custom")],
                        value="off",
                        label="标点停顿预设",
                    )
                with gr.Row():
                    dialogue_comma_pause_ms = gr.Slider(0, 5000, value=100, step=10, label="逗号停顿ms")
                    dialogue_sentence_pause_ms = gr.Slider(0, 5000, value=300, step=10, label="句末停顿ms")
                    dialogue_paragraph_pause_ms = gr.Slider(0, 5000, value=600, step=10, label="段落停顿ms")
                with gr.Row():
                    dialogue_postprocess_preset = gr.Dropdown(
                        choices=[("关闭", "off"), ("人声清晰", "voice_clarity"), ("清晰旁白", "clear_narration"), ("去刺耳", "deharsh"), ("温暖", "warm"), ("归一化", "normalize")],
                        value="off",
                        label="合并音频后处理",
                    )
                    dialogue_postprocess_strength = gr.Slider(0, 1, value=1.0, step=0.05, label="后处理强度")
                with gr.Row():
                    dialogue_seed = gr.Number(value=0, minimum=0, maximum=4294967295, precision=0, label="起始 seed")
                    dialogue_diffusion_steps = gr.Slider(5, 100, value=25, step=1, label="CFM 扩散步数")
                    dialogue_inference_cfg_rate = gr.Slider(0, 1.5, value=0.7, step=0.05, label="CFM 引导强度")
                    dialogue_cfm_temperature = gr.Slider(0.1, 1.5, value=1.0, step=0.05, label="CFM 温度")
            with gr.Accordion("句尾完整性保护与 ASR 校对 · 默认开启", open=False):
                gr.Markdown(
                    "默认优先使用本地 Confucius4-R2T2 核验整句和最后 4 个字（英文/西语/阿语为最后 2 个词）；"
                    "组件不可用、阿拉伯语或 worker 故障时，完整单句安全回退 Whisper；需要词级时间戳时请直接选择 Whisper。"
                    "检测到句尾缺字时最多换 3 个连续 seed 自动重做，首个重试还会补充句末标点帮助模型正确收尾。"
                    "连续三个以上相同中文字或数字仍缺失时，后续候选会自动加入不发声的空格边界，避免模型合并重复字。"
                    "识别文本、CER/WER、句尾差异、词级时间戳和通过状态会写入任务报告。"
                    "回写字幕默认采用实际混音时间；只有通过阈值的识别文本才替换原字幕，低分结果保留原文。"
                    "Confucius Q8 组件随完整整合包提供；Whisper 权重首次使用时下载到启动器用户数据目录的 `asr_models` 文件夹。"
                )
                with gr.Row():
                    dialogue_asr_enabled = gr.Checkbox(value=True, label="生成后逐句自动 ASR 校对与句尾保护")
                    dialogue_asr_backend = gr.Dropdown(choices=list(ASR_BACKENDS), value="auto", label="ASR 后端")
                    dialogue_asr_model = gr.Dropdown(choices=list(ASR_MODELS), value="base", label="ASR 模型")
                    dialogue_asr_device = gr.Dropdown(
                        choices=["auto", "cuda", "cpu"],
                        value="cpu",
                        label="ASR 设备",
                        info="默认 CPU，避免与 TTS 模型争抢显存；高显存显卡可手动改为 CUDA",
                    )
                    dialogue_asr_threshold = gr.Slider(0, 1, value=0.82, step=0.01, label="ASR 通过阈值")
                    dialogue_asr_retry_count = gr.Slider(
                        0,
                        3,
                        value=3,
                        step=1,
                        label="校对失败自动重试次数",
                        info="推荐 3 次；优先保留句尾完整且整句相似度更高的一次，大批量会增加耗时",
                    )
                with gr.Row():
                    subtitle_timing_mode = gr.Dropdown(
                        choices=[("实际混音时间（推荐）", "actual"), ("原始字幕时间", "original")],
                        value="actual",
                        label="回写字幕时间",
                    )
                    subtitle_text_mode = gr.Dropdown(
                        choices=[
                            ("仅使用通过校对的 ASR 文本", "asr_passed"),
                            ("始终使用 ASR 文本", "asr_all"),
                            ("始终保留原字幕（推荐）", "original"),
                        ],
                        value="original",
                        label="回写字幕文本",
                    )
                    subtitle_include_role = gr.Checkbox(value=True, label="回写字幕保留 [角色] 前缀")
            with gr.Row(elem_classes=["t8-dialogue-tools"]):
                preview_dialogue_button = gr.Button("解析并检查角色")
                refresh_timeline_button = gr.Button("手动刷新可视化时间轴")
                move_dialogue_line_up_button = gr.Button("↑ 上移所选台词")
                move_dialogue_line_down_button = gr.Button("↓ 下移所选台词")
            with gr.Row(elem_classes=["t8-action-dock", "t8-dialogue-action-dock"]):
                dialogue_dock_progress = gr.HTML(
                    render_dialogue_dock_progress(
                        phase="多角色配音",
                        detail="先解析并确认角色；任务运行时这里会持续显示进度",
                    ),
                    elem_classes=["t8-dock-progress-host"],
                )
                generate_dialogue_button = gr.Button(
                    "生成全部台词",
                    variant="primary",
                    elem_classes=["t8-generate"],
                    min_width=210,
                    scale=0,
                )
                enqueue_dialogue_button = gr.Button(
                    "加入队列",
                    variant="secondary",
                    min_width=110,
                    scale=0,
                )
                dialogue_combined_download = gr.DownloadButton(
                    "下载合并音频 WAV",
                    value=None,
                    variant="secondary",
                    elem_classes=["t8-download"],
                    min_width=150,
                    scale=0,
                )
                stop_dialogue_button = gr.Button(
                    "停止多角色任务",
                    variant="stop",
                    elem_classes=["t8-stop"],
                    min_width=132,
                    scale=0,
                )
            dialogue_status = gr.Markdown("请先在“角色音色库”保存脚本中使用的角色。")
            gr.Markdown(
                "**逐句情感速写：** 留空=继承角色；`text:生气、急促;strength=0.8`；"
                "`vector:0,0.8,0,0,0,0,0,0;strength=0.85`。向量顺序："
                "喜、怒、哀、惧、厌恶、低落、惊喜、平静。"
            )
            dialogue_preview = gr.Dataframe(
                headers=TIMELINE_HEADERS,
                # Time cells are text on purpose: Gradio numeric cells coerce
                # blanks to 0 after a queued run, which can corrupt untimed
                # batch scripts on the second generation. Validation remains
                # strict in apply_timeline_edits().
                datatype=["number", "str", "str", "str", "str", "number", "str", "str"],
                type="array",
                interactive=True,
                wrap=True,
                label="可编辑时间轴（表格与下方可拖拽轨道双向同步；最后一列可逐句改情感）",
                elem_classes=["t8-dialogue-preview"],
            )
            with gr.Accordion("逐句情感速查 + 可编辑时间轴导入 / 导出", open=False):
                gr.Markdown(
                    "每行最后一列支持：`text:自然语言描述`、"
                    "`vector:喜,怒,哀,惧,厌恶,低落,惊喜,平静`、`speaker`；"
                    "末尾可加 `;strength=0~1`，向量还可加 `;random=true`。留空继承角色。\n\n"
                    "八维含义：①喜=开心/愉悦；②怒=生气/愤怒；③哀=悲伤/难过；"
                    "④惧=害怕/紧张；⑤厌恶=反感/排斥；⑥低落=消沉/沮丧；"
                    "⑦惊喜=惊讶/意外；⑧平静=中性/从容。每项 0–1，合计超过 0.8 会等比缩放。\n\n"
                    "导出的 JSON/CSV 只保存当前表格（角色、语言、时间、时长、台词、逐句情感），"
                    "适合备份、表格编辑和跨工程复用；不会携带音频或模型。"
                )
                with gr.Row():
                    editable_timeline_format = gr.Dropdown(
                        choices=[("JSON（保真，推荐）", "json"), ("CSV（表格编辑）", "csv")],
                        value="json",
                        label="导出格式",
                    )
                    export_editable_timeline_button = gr.Button(
                        "导出当前可编辑时间轴", variant="secondary"
                    )
                    editable_timeline_download = gr.File(
                        label="时间轴文件下载", interactive=False
                    )
                with gr.Row():
                    editable_timeline_import = gr.File(
                        label="导入可编辑时间轴 JSON / CSV",
                        file_types=[".json", ".csv"],
                        type="filepath",
                    )
                    import_editable_timeline_button = gr.Button(
                        "导入并替换当前时间轴", variant="primary"
                    )
            with gr.Accordion("上下文情感建议 · 默认关闭，确认后才生成", open=False):
                gr.Markdown(
                    "使用本地 QwenEmotion 读取目标台词及前后文，为每句建议八维情感向量和强度。"
                    "结果只写入上方表格最后一列，**不会自动合成音频**；请逐行检查后再点击生成。"
                )
                with gr.Row():
                    dialogue_emotion_context_window = gr.Slider(
                        0,
                        5,
                        value=2,
                        step=1,
                        label="每侧上下文台词数",
                        info="2 表示参考前 2 句和后 2 句；不会混用其他角色的情感",
                    )
                    dialogue_emotion_overwrite = gr.Checkbox(
                        value=False,
                        label="覆盖已有逐句情感",
                        info="默认关闭：保留你已经手工填写的 text:/vector:",
                    )
                    suggest_dialogue_emotion_button = gr.Button(
                        "分析上下文并填入建议",
                        variant="secondary",
                    )
                dialogue_emotion_report = gr.TextArea(
                    label="上下文情感建议报告 JSON",
                    lines=8,
                    interactive=False,
                )
            with gr.Accordion("可拖拽时间轴 · 解析后按需展开", open=False):
                dialogue_timeline_visual = gr.HTML(render_timeline_html([]))
            dialogue_timeline_drag_payload = gr.Textbox(
                value="",
                elem_id="t8-timeline-drag-payload",
                container=False,
                interactive=True,
            )
            dialogue_output = gr.Audio(
                label="合并音频",
                type="filepath",
                show_download_button=True,
            )
            with gr.Accordion("字幕、逐句文件与生成报告 · 生成后展开", open=False):
                dialogue_archive = gr.File(label="逐句音频 + combined.wav + report.json + rewritten.srt", interactive=False)
                dialogue_rewritten_srt = gr.File(label="自动回写字幕 SRT", interactive=False)
                dialogue_report = gr.TextArea(label="生成报告 JSON", lines=10, interactive=False)
                gr.Markdown(
                    "完成提示与 `report.json > performance` 会记录真实生成耗时、音频时长、RTF、"
                    "CUDA 分配峰值、缓存峰值及相对模型常驻显存的本次生成增量。"
                )
            with gr.Accordion("任务恢复、单句重试与工程管理 · 按需展开", open=False):
                gr.Markdown(
                    "每完成一条台词就立即保存任务清单。软件意外关闭后，选择任务并继续即可跳过已完成台词；"
                    "填写台词序号后可只重做该句并重新合并。"
                )
                with gr.Row():
                    dialogue_task_select = gr.Dropdown(
                        choices=task_choices(output_dir),
                        label="已保存任务",
                    )
                    refresh_dialogue_tasks_button = gr.Button("刷新任务列表")
                    resume_dialogue_task_button = gr.Button("继续所选任务", variant="primary")
                with gr.Row():
                    retry_dialogue_line_number = gr.Number(
                        value=1,
                        minimum=1,
                        precision=0,
                        label="要重做的台词序号",
                    )
                    retry_dialogue_line_button = gr.Button("重做选中/指定句并重新合并")
                    rebuild_dialogue_timeline_button = gr.Button("按编辑时间轴重新混音（不重新生成）")
                with gr.Accordion("完整配音工程导入 / 导出", open=False):
                    gr.Markdown(
                        "工程包会保存脚本/SRT、角色与情感、全部生成参数、可编辑时间轴、"
                        "逐句 WAV、合并音频、字幕和报告，并附带当前任务使用的便携音色包。"
                    )
                    with gr.Row():
                        export_dialogue_project_button = gr.Button(
                            "导出当前任务工程", variant="secondary"
                        )
                        dialogue_project_download = gr.File(
                            label="完整工程包下载", interactive=False
                        )
                    with gr.Row():
                        dialogue_project_import = gr.File(
                            label="导入 .indextts-project.zip",
                            file_types=[".zip"],
                            type="filepath",
                        )
                        project_voice_conflict = gr.Dropdown(
                            choices=[
                                ("同名音色自动改名", "rename"),
                                ("同名音色覆盖", "replace"),
                                ("同名音色跳过", "skip"),
                            ],
                            value="rename",
                            label="工程内音色冲突处理",
                        )
                        import_dialogue_project_button = gr.Button(
                            "导入并打开工程", variant="primary"
                        )
                gr.Markdown(
                    "操作：可直接拖动下方音频块改变位置，或拖动左右手柄改变起止时间；"
                    "靠近其他台词边界和 ASR 逐字时间点会自动吸附，按住 Alt 可临时关闭吸附。"
                    "每次拖动都会自动同步上方表格并选中该句；修改台词/角色/语言/逐句情感后，"
                    "点击“重做选中/指定句并重新合并”，只重新生成这一句，其他逐句 WAV 直接复用。"
                )
                dialogue_task_status = gr.Markdown("尚未选择任务。")
                new_dialogue_task_state = gr.Textbox(value="", visible=False)
                no_force_line_state = gr.Number(value=0, precision=0, visible=False)

        with gr.Tab("环境与可选加速"):
            gr.Markdown(
                "加速模式在 Electron 启动页选择，修改后需要重启推理服务。"
                "基础模式不需要 DeepSpeed、FlashAttention 或 Triton；缺少时会自动回退，不影响普通推理。"
            )
            gr.Markdown(
                acceleration_summary
                or "### 当前运行状态正常\n\n实际加速状态尚未提供；需要排查时请查看桌面日志。"
            )
            with gr.Accordion("技术诊断 JSON（排错时展开或复制）", open=False):
                gr.Code(
                    label="完整加速能力报告",
                    value=acceleration_report,
                    language="json",
                    interactive=False,
                    lines=24,
                )
            gr.Markdown(
                "- `auto_safe`：只在工具链齐全时使用 BigVGAN CUDA 融合核。\n"
                "- `torch_compile`：需要可选 Triton，首次生成有编译开销。\n"
                "- `gpt_accel`：需要 FlashAttention + Triton；不兼容采样参数会自动走普通 GPT。\n"
                "- `deepspeed`：仅显式选择时使用；Windows 包固定使用兼容的 FP16 GPT 内核，初始化失败会自动回退。"
            )
            with gr.Accordion("模型与显存生命周期 · 默认空闲 10 分钟自动释放", open=False):
                gr.Markdown(
                    "这里只管理本整合包加载的 IndexTTS 2.5 模型，不会清理其他程序。"
                    "手动或自动释放后，下次生成会自动重新加载模型。"
                )
                with gr.Row():
                    release_after_generation = gr.Checkbox(
                        value=memory_policy["release_after_generation"],
                        label="每次生成后释放模型",
                    )
                    idle_release_seconds = gr.Number(
                        value=memory_policy["idle_seconds"],
                        minimum=0,
                        maximum=86400,
                        precision=0,
                        label="空闲自动释放（秒，0=关闭）",
                    )
                    recycle_after_generations = gr.Number(
                        value=memory_policy["recycle_after_generations"],
                        minimum=0,
                        maximum=1000,
                        precision=0,
                        label="连续生成多少次后重载（0=关闭）",
                    )
                with gr.Row():
                    apply_memory_policy_button = gr.Button("应用显存策略", variant="primary")
                    refresh_model_status_button = gr.Button("刷新模型状态")
                    release_model_button = gr.Button("立即释放 IndexTTS 模型", variant="stop")
                model_memory_status = gr.TextArea(
                    label="模型与 CUDA 显存状态",
                    value=refresh_model_status_event(),
                    lines=12,
                    interactive=False,
                )
            with gr.Accordion("参考条件缓存管理", open=False):
                gr.Markdown(
                    "音色和情感参考编码结果会按音频内容、模型版本、精度及参考设备隔离缓存。"
                    "重复使用同一参考音频可跳过参考编码；清理缓存不会删除原音频或模型。"
                )
                with gr.Row():
                    refresh_reference_cache_button = gr.Button("刷新参考缓存状态")
                    clear_reference_cache_button = gr.Button(
                        "清理参考条件缓存", variant="stop"
                    )
                reference_cache_status = gr.TextArea(
                    label="参考缓存条目、容量与命中统计",
                    value=refresh_reference_cache_event(),
                    lines=13,
                    interactive=False,
                )

        with gr.Tab("实验 audio.cpp 后端"):
            gr.Markdown(
                "这是与默认 Python 推理完全隔离的可选后端，不会自动替换当前模型。"
                "现在可一键安装经过 Release SHA-256 校验的 Windows 运行时，并从"
                f" [官方 GGUF 仓库](https://huggingface.co/{AUDIOCPP_MODEL_REPOSITORY}) 自动下载固定 revision 模型。"
                "Q8 模型约 3.5GB；下载支持断点续传，CUDA 安装会同时包含匹配的官方 CUDA 12.4 运行库。"
                "其文本归一化实现与官方 Python 路径并非所有边界输入都完全一致，"
                "请先对中文、英语、日语、西语和阿语做试听对比。"
            )
            with gr.Accordion("一键安装 / 更新可选组件 · 按需展开", open=False):
                with gr.Row():
                    audiocpp_install_backend = gr.Dropdown(
                        choices=[
                            ("NVIDIA CUDA 12.4（含运行库）", "cuda"),
                            ("Vulkan（NVIDIA/AMD/Intel）", "vulkan"),
                            ("CPU", "cpu"),
                        ],
                        value="cuda",
                        label="运行时版本",
                    )
                    audiocpp_quantization = gr.Dropdown(
                        choices=[
                            ("Q8_0 · 约 3.5GB（推荐）", "q8_0"),
                            ("F16 · 约 4.5GB", "f16"),
                            ("原始精度 · 约 7.9GB", "original"),
                        ],
                        value="q8_0",
                        label="GGUF 模型精度",
                    )
                with gr.Row():
                    audiocpp_install_runtime_button = gr.Button("安装/更新运行时")
                    audiocpp_install_model_button = gr.Button("下载/校验 GGUF 模型")
                    audiocpp_install_all_button = gr.Button(
                        "一键安装完整 audio.cpp", variant="primary"
                    )
                    audiocpp_refresh_status_button = gr.Button("刷新组件状态")
            with gr.Row():
                audiocpp_executable = gr.Textbox(
                    label="audiocpp_cli.exe 绝对路径",
                    value=audiocpp_initial_status.get("executable") or "",
                    placeholder=r"D:\audio.cpp\audiocpp_cli.exe",
                )
                audiocpp_model_dir = gr.Textbox(
                    label="IndexTTS2.5-GGUF 模型目录或 GGUF 路径",
                    value=audiocpp_initial_status.get("modelPath") or "",
                    placeholder=r"D:\models\IndexTTS2.5-GGUF",
                )
                audiocpp_probe_button = gr.Button("检测 CLI")
            with gr.Row():
                with gr.Column():
                    audiocpp_speaker = reference_audio("audio.cpp 音色参考 WAV", "t8-reference-cpp")
                audiocpp_text = gr.TextArea(
                    label="audio.cpp 待合成文本",
                    value="这是隔离的 audio.cpp IndexTTS 2.5 实验后端。",
                    lines=5,
                )
            with gr.Row():
                audiocpp_language = gr.Dropdown(
                    choices=[("自动", "AUTO"), *LANGUAGE_CHOICES],
                    value="ZH",
                    label="语言",
                )
                audiocpp_backend = gr.Dropdown(
                    choices=["cuda", "cpu", "vulkan", "hip"],
                    value=audiocpp_initial_status.get("installedBackend") or "cuda",
                    label="audio.cpp 计算后端",
                )
                audiocpp_duration = gr.Slider(
                    0.5,
                    2.0,
                    value=1.0,
                    step=0.05,
                    label="官方时长适配倍率（无单位）",
                )
                audiocpp_memory_saver = gr.Checkbox(
                    value=True,
                    label="请求阶段结束后释放临时图",
                )
            audiocpp_emotion_text = gr.Textbox(
                label="情感描述（可选）",
                placeholder="例如：平静而坚定",
            )
            audiocpp_generate_button = gr.Button("使用 audio.cpp 实验后端生成", variant="primary")
            with gr.Row(equal_height=True):
                audiocpp_output = gr.Audio(
                    label="audio.cpp 生成结果",
                    type="filepath",
                    show_download_button=True,
                    scale=8,
                )
                audiocpp_download = gr.DownloadButton(
                    "下载 audio.cpp 音频",
                    value=None,
                    variant="primary",
                    min_width=190,
                    scale=2,
                    interactive=False,
                )
            audiocpp_report = gr.TextArea(
                label="audio.cpp 探测/生成报告 JSON",
                value=json.dumps(audiocpp_initial_status, ensure_ascii=False, indent=2),
                lines=14,
                interactive=False,
            )

        with gr.Tab("生成历史"):
            gr.Markdown(
                "## 生成历史\n"
                "紧凑浏览最近结果；选择记录后可直接试听、复制文本、下载附件或在文件夹中定位。"
            )
            initial_history_items = query_history_items(output_dir, limit=50)
            initial_history_count = history_record_count(output_dir)
            with gr.Row(elem_classes=["t8-history-toolbar"]):
                history_search = gr.Textbox(
                    label="搜索历史",
                    placeholder="搜索台词、时间、情感或语言",
                    scale=4,
                )
                history_kind_filter = gr.Dropdown(
                    choices=[("全部类型", "all"), ("单句生成", "single"), ("多角色 / 批量", "dialogue")],
                    value="all",
                    label="类型",
                    scale=2,
                )
                history_language_filter = gr.Dropdown(
                    choices=[
                        ("全部语言", "all"),
                        ("中文", "ZH"),
                        ("英语", "EN"),
                        ("日语", "JA"),
                        ("西班牙语", "ES"),
                        ("阿拉伯语", "AR"),
                        ("多语言", "MULTI"),
                    ],
                    value="all",
                    label="语言",
                    scale=2,
                )
                history_limit = gr.Dropdown(
                    choices=[25, 50, 100, 200],
                    value=50,
                    label="显示条数",
                    scale=1,
                )
                refresh_history = gr.Button("刷新 / 搜索", variant="primary", scale=1, min_width=120)
                history_open_output_button = gr.Button("打开输出文件夹", scale=1, min_width=130)
            history_count = gr.Markdown(
                f"显示最近 {len(initial_history_items)} 条；当前历史共 {initial_history_count} 条。",
                elem_classes=["t8-history-count"],
            )
            with gr.Row(equal_height=False, elem_classes=["t8-history-layout"]):
                with gr.Column(scale=6, min_width=680, elem_classes=["t8-history-list"]):
                    history = gr.Dataframe(
                        headers=["记录", "时间", "类型", "语言", "内容摘要", "时长", "状态"],
                        value=history_table_rows(initial_history_items),
                        datatype=["str", "str", "str", "str", "str", "str", "str"],
                        interactive=False,
                        wrap=False,
                        line_breaks=False,
                        max_height=560,
                        column_widths=[90, 150, 125, 70, "45%", 80, 100],
                        show_search="none",
                        label="历史记录（点击任意单元格查看详情）",
                        elem_classes=["t8-history-table"],
                    )
                with gr.Column(scale=4, min_width=390, elem_classes=["t8-history-detail"]):
                    history_detail_status = gr.Markdown(
                        "请从左侧选择一条记录查看详情、试听或下载。",
                        elem_classes=["t8-history-detail-card"],
                    )
                    history_audio = gr.Audio(
                        label="结果试听",
                        type="filepath",
                        interactive=False,
                        show_download_button=True,
                    )
                    with gr.Accordion("文本与生成参数 · 可复制", open=True):
                        history_original_text = gr.Textbox(
                            label="原始文本",
                            lines=3,
                            max_lines=8,
                            interactive=False,
                            show_copy_button=True,
                        )
                        history_resolved_text = gr.Textbox(
                            label="实际发音文本",
                            lines=3,
                            max_lines=8,
                            interactive=False,
                            show_copy_button=True,
                        )
                        history_parameters = gr.Textbox(
                            label="生成参数与性能",
                            lines=7,
                            max_lines=14,
                            interactive=False,
                            show_copy_button=True,
                        )
                    with gr.Row(elem_classes=["t8-history-actions"]):
                        history_audio_download = gr.DownloadButton(
                            "下载音频", value=None, variant="primary", interactive=False, size="sm"
                        )
                        history_archive_download = gr.DownloadButton(
                            "下载逐句 ZIP", value=None, interactive=False, size="sm"
                        )
                    with gr.Row(elem_classes=["t8-history-actions"]):
                        history_subtitle_download = gr.DownloadButton(
                            "下载字幕", value=None, interactive=False, size="sm"
                        )
                        history_report_download = gr.DownloadButton(
                            "下载报告", value=None, interactive=False, size="sm"
                        )
                    history_reveal_button = gr.Button("在文件夹中定位", variant="secondary")
                    history_reveal_path = gr.Textbox(value="", visible=False)

        with gr.Tab("任务队列"):
            gr.Markdown(
                "单句、多角色和 SRT 共用一个顺序队列；配置保存在用户数据目录，"
                "关闭桌面程序后仍会保留，未完成任务下次可继续。"
            )
            with gr.Accordion("队列使用说明 · 按需展开", open=False):
                gr.Markdown(
                    "先在语音生成或多角色页设置好参数并点击“加入队列”，然后回到这里统一执行。"
                    "任务按加入顺序逐个运行；失败不会丢失，可选中后重新排队。"
                )
            with gr.Row():
                run_job_queue_button = gr.Button("执行全部等待任务", variant="primary")
                stop_job_queue_button = gr.Button("停止队列执行", variant="stop")
                refresh_job_queue_button = gr.Button("刷新队列")
            job_queue_status = gr.Markdown(
                queue_notice or f"当前有 {len(job_queue.pending())} 个任务等待执行。"
            )
            job_queue_table = gr.Dataframe(
                headers=["任务编号", "类型", "状态", "摘要", "结果文件", "错误", "更新时间"],
                value=job_queue.rows(),
                datatype=["str", "str", "str", "str", "str", "str", "str"],
                interactive=False,
                wrap=True,
                label="持久任务队列",
            )
            with gr.Row():
                queue_job_select = gr.Dropdown(
                    choices=job_queue.choices(),
                    label="选择任务",
                    allow_custom_value=False,
                )
                retry_queue_job_button = gr.Button("失败/取消任务重新排队")
                cancel_queue_job_button = gr.Button("取消等待任务", variant="stop")

        return_launcher_button.click(
            fn=None,
            js="""async () => {
              if (!window.desktopApi?.showLauncher) {
                window.alert('此按钮仅在 T8star-Aix 桌面整合包中可用。');
                return;
              }
              const state = await window.desktopApi.getState();
              const keepsApi = state?.apiMode === 'api-only' || state?.apiMode === 'attached';
              const message = keepsApi
                ? '返回启动配置后，独立 API 服务会继续运行。是否继续？'
                : '返回启动配置会停止当前模型并释放显存，是否继续？';
              if (window.confirm(message)) {
                void window.desktopApi.showLauncher();
              }
            }""",
            queue=False,
        )
        open_output_directory_button.click(
            fn=None,
            js="""() => {
              if (window.desktopApi?.openOutputDirectory) void window.desktopApi.openOutputDirectory();
              else window.alert('此按钮仅在 T8star-Aix 桌面整合包中可用。');
            }""",
            queue=False,
        )
        open_logs_directory_button.click(
            fn=None,
            js="""() => {
              if (window.desktopApi?.openLogs) void window.desktopApi.openLogs();
              else window.alert('此按钮仅在 T8star-Aix 桌面整合包中可用。');
            }""",
            queue=False,
        )
        open_data_directory_button.click(
            fn=None,
            js="""() => {
              if (window.desktopApi?.openDataDirectory) void window.desktopApi.openDataDirectory();
              else window.alert('此按钮仅在 T8star-Aix 桌面整合包中可用。');
            }""",
            queue=False,
        )
        history_open_output_button.click(
            fn=None,
            js="""() => {
              if (window.desktopApi?.openOutputDirectory) void window.desktopApi.openOutputDirectory();
              else window.alert('此按钮仅在 T8star-Aix 桌面整合包中可用。');
            }""",
            queue=False,
        )
        history_reveal_button.click(
            fn=None,
            inputs=history_reveal_path,
            js="""async (target) => {
              if (!target) {
                window.alert('这条记录没有可定位的本地文件。');
                return;
              }
              if (!window.desktopApi?.revealOutputItem) {
                window.alert('“在文件夹中定位”仅在 T8star-Aix 桌面整合包中可用。');
                return;
              }
              try {
                await window.desktopApi.revealOutputItem(target);
              } catch (error) {
                window.alert(`无法定位文件：${error?.message || error}`);
              }
            }""",
            queue=False,
        )
        history_detail_outputs = [
            history_detail_status,
            history_audio,
            history_original_text,
            history_resolved_text,
            history_parameters,
            history_audio_download,
            history_archive_download,
            history_subtitle_download,
            history_report_download,
            history_reveal_path,
        ]
        history_refresh_inputs = [
            history_search,
            history_kind_filter,
            history_language_filter,
            history_limit,
        ]
        history_refresh_outputs = [history, history_count, *history_detail_outputs]
        refresh_history.click(
            refresh_history_event,
            inputs=history_refresh_inputs,
            outputs=history_refresh_outputs,
            queue=False,
        )
        history_search.submit(
            refresh_history_event,
            inputs=history_refresh_inputs,
            outputs=history_refresh_outputs,
            queue=False,
        )
        history_kind_filter.change(
            refresh_history_event,
            inputs=history_refresh_inputs,
            outputs=history_refresh_outputs,
            queue=False,
        )
        history_language_filter.change(
            refresh_history_event,
            inputs=history_refresh_inputs,
            outputs=history_refresh_outputs,
            queue=False,
        )
        history_limit.change(
            refresh_history_event,
            inputs=history_refresh_inputs,
            outputs=history_refresh_outputs,
            queue=False,
        )
        history.select(
            select_history_event,
            inputs=history,
            outputs=history_detail_outputs,
            queue=False,
        )

        apply_memory_policy_button.click(
            update_memory_policy_event,
            inputs=[
                release_after_generation,
                idle_release_seconds,
                recycle_after_generations,
            ],
            outputs=model_memory_status,
            queue=False,
        )
        refresh_model_status_button.click(
            refresh_model_status_event,
            outputs=model_memory_status,
            queue=False,
        )
        release_model_button.click(
            release_model_event,
            outputs=model_memory_status,
            queue=False,
        )
        refresh_reference_cache_button.click(
            refresh_reference_cache_event,
            outputs=reference_cache_status,
            queue=False,
        )
        clear_reference_cache_button.click(
            clear_reference_cache_event,
            outputs=reference_cache_status,
            queue=False,
        )
        audiocpp_refresh_status_button.click(
            audiocpp_status_event,
            outputs=[
                audiocpp_executable,
                audiocpp_model_dir,
                audiocpp_backend,
                audiocpp_report,
            ],
            queue=False,
        )
        audiocpp_install_runtime_button.click(
            install_audiocpp_runtime_event,
            inputs=audiocpp_install_backend,
            outputs=[
                audiocpp_executable,
                audiocpp_model_dir,
                audiocpp_backend,
                audiocpp_report,
            ],
            concurrency_limit=1,
        )
        audiocpp_install_model_button.click(
            install_audiocpp_model_event,
            inputs=audiocpp_quantization,
            outputs=[
                audiocpp_executable,
                audiocpp_model_dir,
                audiocpp_backend,
                audiocpp_report,
            ],
            concurrency_limit=1,
        )
        audiocpp_install_all_button.click(
            install_audiocpp_all_event,
            inputs=[audiocpp_install_backend, audiocpp_quantization],
            outputs=[
                audiocpp_executable,
                audiocpp_model_dir,
                audiocpp_backend,
                audiocpp_report,
            ],
            concurrency_limit=1,
        )
        audiocpp_probe_button.click(
            probe_audiocpp_event,
            inputs=audiocpp_executable,
            outputs=audiocpp_report,
            queue=False,
        )
        audiocpp_generation_event = audiocpp_generate_button.click(
            generate_audiocpp_event,
            inputs=[
                audiocpp_executable,
                audiocpp_model_dir,
                audiocpp_speaker,
                audiocpp_text,
                audiocpp_language,
                audiocpp_backend,
                audiocpp_duration,
                audiocpp_emotion_text,
                audiocpp_memory_saver,
            ],
            outputs=[audiocpp_output, audiocpp_report],
            concurrency_limit=1,
        )
        audiocpp_generation_event.then(
            sync_audiocpp_download_event,
            inputs=audiocpp_output,
            outputs=audiocpp_download,
            queue=False,
        )

        gr.HTML(
            '<div class="t8-footer">基于 Bilibili IndexTTS 2.5 · 非官方桌面整合版 · 本地离线推理</div>'
        )

        emotion_mode.change(
            change_emotion_mode,
            inputs=emotion_mode,
            outputs=[emotion_audio_group, emotion_vector_group, emotion_text_group, emotion_weight_group],
            queue=False,
        )
        voice_emotion_mode.change(
            change_emotion_mode,
            inputs=voice_emotion_mode,
            outputs=[
                voice_emotion_audio_group,
                voice_emotion_vector_group,
                voice_emotion_text_group,
                voice_emotion_strength_group,
            ],
            queue=False,
        )
        insert_annotation_button.click(
            insert_annotation_event,
            inputs=[text, annotation_term, annotation_reading, annotation_language],
            outputs=[text, pronunciation_report],
            queue=False,
        )
        quick_pronunciation_example_button.click(
            fill_chinese_pronunciation_example_event,
            outputs=[text, language, pronunciation_report],
            queue=False,
        )
        inspect_reference_button.click(
            inspect_reference_event,
            inputs=[
                prompt_audio,
                reference_auto_prepare,
                reference_maximum_seconds,
                reference_padding_ms,
            ],
            outputs=[
                prompt_audio,
                reference_quality_summary,
                reference_quality_report,
                reference_waveform,
            ],
            queue=False,
        )
        prompt_audio.change(
            analyze_reference_event,
            inputs=prompt_audio,
            outputs=[reference_quality_summary, reference_quality_report, reference_waveform],
            queue=False,
        )
        single_voice_select.change(
            load_single_voice_event,
            inputs=single_voice_select,
            outputs=[prompt_audio, single_voice_status],
            queue=False,
        )
        refresh_single_voice_button.click(
            refresh_single_voice_event,
            inputs=single_voice_select,
            outputs=[single_voice_select, prompt_audio, single_voice_status],
            queue=False,
        )
        dictionary_editor_components = [
            dictionary_entry_term,
            dictionary_entry_language,
            dictionary_entry_reading,
            dictionary_entry_enabled,
            dictionary_entry_case,
        ]
        dictionary_table_editor_outputs = [
            dictionary_table,
            dictionary_entry_select,
            *dictionary_editor_components,
            pronunciation_report,
        ]
        dictionary_entry_select.input(
            select_dictionary_entry_event,
            inputs=[dictionary_table, dictionary_entry_select],
            outputs=[*dictionary_editor_components, pronunciation_report],
            queue=False,
        )
        upsert_dictionary_entry_button.click(
            upsert_dictionary_entry_event,
            inputs=[
                dictionary_table,
                dictionary_entry_select,
                *dictionary_editor_components,
            ],
            outputs=dictionary_table_editor_outputs,
            queue=False,
        )
        clear_dictionary_editor_button.click(
            clear_dictionary_editor_event,
            outputs=[
                dictionary_entry_select,
                *dictionary_editor_components,
                pronunciation_report,
            ],
            queue=False,
        )
        delete_dictionary_entry_button.click(
            delete_dictionary_entry_event,
            inputs=[dictionary_table, dictionary_entry_select],
            outputs=dictionary_table_editor_outputs,
            queue=False,
        )
        save_dictionary_button.click(
            save_dictionary_event,
            inputs=[dictionary_table],
            outputs=[pronunciation_report],
            queue=False,
        )
        load_examples_button.click(
            load_examples_event,
            outputs=dictionary_table_editor_outputs,
            queue=False,
        )
        import_dictionary_button.click(
            import_dictionary_event,
            inputs=[import_dictionary_file],
            outputs=dictionary_table_editor_outputs,
            queue=False,
        )
        export_dictionary_button.click(
            export_dictionary_event,
            inputs=[dictionary_table],
            outputs=[exported_dictionary_file, pronunciation_report],
            queue=False,
        )
        dictionary_search_button.click(
            search_dictionary_event,
            inputs=[dictionary_table, dictionary_search],
            outputs=[dictionary_search_result],
            queue=False,
        )
        pronunciation_preview_button.click(
            preview_pronunciation_event,
            inputs=[text, language, dictionary_table],
            outputs=[pronunciation_preview, pronunciation_report],
            queue=False,
        )
        segment_preview_button.click(
            preview_segments_event,
            inputs=[
                text,
                language,
                dictionary_table,
                text_normalization,
                segmentation_mode,
                max_text_tokens,
                pause_preset,
                comma_pause_ms,
                sentence_pause_ms,
                paragraph_pause_ms,
            ],
            outputs=[segment_preview_table, segment_preflight_text, segment_preview_status],
            queue=False,
        )
        apply_preflight_text_button.click(
            apply_preflight_text_event,
            inputs=segment_preflight_text,
            outputs=[text, segment_preview_status],
            queue=False,
        )
        save_voice_button.click(
            save_voice_event,
            inputs=[
                voice_name,
                voice_audio,
                voice_language,
                voice_emotion_mode,
                voice_emotion_audio,
                voice_emotion_text,
                voice_emotion_strength,
                voice_random_emotion,
                voice_tags,
                voice_favorite,
                voice_notes,
                *voice_vector_controls,
                voice_dictionary,
                delete_voice_select,
                voice_update_selected,
            ],
            outputs=[
                voice_table,
                delete_voice_select,
                dialogue_default_role,
                single_voice_select,
                prompt_audio,
                single_voice_status,
                voice_update_selected,
                voice_status,
            ],
            queue=False,
        )
        voice_editor_outputs = [
            voice_name,
            voice_audio,
            voice_language,
            voice_emotion_mode,
            voice_emotion_audio,
            voice_emotion_text,
            voice_emotion_strength,
            voice_random_emotion,
            *voice_vector_controls,
            voice_dictionary,
            voice_tags,
            voice_favorite,
            voice_notes,
            voice_update_selected,
            voice_status,
        ]
        load_voice_button.click(
            load_voice_event,
            inputs=[delete_voice_select],
            outputs=voice_editor_outputs,
            queue=False,
        )
        new_voice_button.click(
            new_voice_event,
            inputs=[],
            outputs=[*voice_editor_outputs, delete_voice_select],
            queue=False,
        )
        delete_voice_button.click(
            delete_voice_event,
            inputs=[delete_voice_select, single_voice_select],
            outputs=[
                voice_table,
                delete_voice_select,
                dialogue_default_role,
                single_voice_select,
                prompt_audio,
                single_voice_status,
                voice_update_selected,
                voice_status,
            ],
            queue=False,
        )
        filter_voice_button.click(
            filter_voice_library_event,
            inputs=[voice_search, voice_tag_filter, voice_favorites_only],
            outputs=[voice_table, voice_status],
            queue=False,
        )
        import_voice_bundle_button.click(
            import_voice_bundle_event,
            inputs=[voice_bundle_import, voice_import_conflict],
            outputs=[
                voice_table,
                delete_voice_select,
                dialogue_default_role,
                single_voice_select,
                voice_status,
            ],
            queue=False,
        )
        export_voice_bundle_button.click(
            export_voice_bundle_event,
            inputs=[delete_voice_select, export_all_voices],
            outputs=[voice_bundle_download, voice_status],
            queue=False,
        )
        import_dialogue_button.click(
            import_script_event,
            inputs=[dialogue_file],
            outputs=[dialogue_script, dialogue_type],
            queue=False,
        )
        load_batch_example_button.click(
            lambda: (SAMPLE_BATCH_SCRIPT, "batch"),
            outputs=[dialogue_script, dialogue_type],
            queue=False,
        )
        load_srt_example_button.click(
            lambda: (SAMPLE_SRT_SCRIPT, "srt"),
            outputs=[dialogue_script, dialogue_type],
            queue=False,
        )
        timing_help_inputs = [
            dialogue_type,
            timeline_policy,
            fit_srt_slots,
            slot_duration_mode,
            fit_tolerance_ms,
            batch_gap_ms,
        ]
        for timing_control in timing_help_inputs:
            timing_control.change(
                describe_dialogue_timing_settings,
                inputs=timing_help_inputs,
                outputs=timeline_settings_summary,
                queue=False,
            )
        preview_dialogue_button.click(
            preview_dialogue_event,
            inputs=[dialogue_type, dialogue_script, dialogue_default_role, dialogue_default_language],
            outputs=[dialogue_preview, dialogue_timeline_visual, dialogue_status],
            queue=False,
        )
        export_editable_timeline_button.click(
            export_editable_timeline_event,
            inputs=[
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                editable_timeline_format,
            ],
            outputs=[editable_timeline_download, dialogue_status],
            queue=False,
        )
        import_editable_timeline_button.click(
            import_editable_timeline_event,
            inputs=[
                editable_timeline_import,
                dialogue_default_role,
                dialogue_default_language,
            ],
            outputs=[
                dialogue_type,
                dialogue_script,
                dialogue_preview,
                dialogue_timeline_visual,
                dialogue_status,
                retry_dialogue_line_number,
            ],
            queue=False,
        )
        refresh_timeline_button.click(
            refresh_timeline_event,
            inputs=[
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                dialogue_report,
            ],
            outputs=[dialogue_timeline_visual, dialogue_status],
            queue=False,
        )
        dialogue_move_inputs = [
            dialogue_type,
            dialogue_script,
            dialogue_default_role,
            dialogue_default_language,
            dialogue_preview,
            retry_dialogue_line_number,
            dialogue_report,
        ]
        dialogue_move_outputs = [
            dialogue_preview,
            dialogue_timeline_visual,
            dialogue_status,
            retry_dialogue_line_number,
        ]
        move_dialogue_line_up_button.click(
            move_dialogue_line_up_event,
            inputs=dialogue_move_inputs,
            outputs=dialogue_move_outputs,
            queue=False,
        )
        move_dialogue_line_down_button.click(
            move_dialogue_line_down_event,
            inputs=dialogue_move_inputs,
            outputs=dialogue_move_outputs,
            queue=False,
        )
        dialogue_preview.input(
            refresh_timeline_event,
            inputs=[
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                dialogue_report,
            ],
            outputs=[dialogue_timeline_visual, dialogue_status],
            queue=False,
        )
        dialogue_timeline_drag_payload.input(
            apply_timeline_drag_event,
            inputs=[
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                dialogue_timeline_drag_payload,
                dialogue_report,
            ],
            outputs=[
                dialogue_preview,
                dialogue_timeline_visual,
                dialogue_task_status,
                retry_dialogue_line_number,
            ],
            queue=False,
        )
        suggest_dialogue_emotion_button.click(
            suggest_dialogue_emotions_event,
            inputs=[
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                dialogue_emotion_context_window,
                dialogue_emotion_overwrite,
            ],
            outputs=[
                dialogue_preview,
                dialogue_timeline_visual,
                dialogue_status,
                dialogue_emotion_report,
            ],
            concurrency_limit=1,
        )
        preset_select.change(
            lambda value: value or "", inputs=preset_select, outputs=preset_name, queue=False
        )
        preset_advanced_components = [
            do_sample,
            temperature,
            top_p,
            top_k,
            num_beams,
            repetition_penalty,
            length_penalty,
            max_mel_tokens,
            seed,
            diffusion_steps,
            inference_cfg_rate,
            cfm_temperature,
            stream_preview,
            segmentation_mode,
            max_text_tokens,
            segment_silence_ms,
            pause_preset,
            comma_pause_ms,
            sentence_pause_ms,
            paragraph_pause_ms,
            text_normalization,
            target_duration_mode,
            target_duration_seconds,
            postprocess_preset,
            postprocess_strength,
        ]
        preset_state_components = [
            prompt_audio,
            text,
            language,
            duration_factor,
            emotion_mode,
            emotion_audio,
            emotion_weight,
            emotion_text,
            random_emotion,
            *vector_controls,
            pronunciation_strict,
            *preset_advanced_components,
        ]
        save_preset_button.click(
            save_preset_event,
            inputs=[
                preset_name,
                prompt_audio,
                text,
                language,
                duration_factor,
                emotion_mode,
                emotion_audio,
                emotion_weight,
                emotion_text,
                random_emotion,
                pronunciation_strict,
                *vector_controls,
                *preset_advanced_components,
            ],
            outputs=[preset_select, preset_status],
            queue=False,
        )
        preset_load_event = load_preset_button.click(
            load_preset_event,
            inputs=preset_select,
            outputs=[*preset_state_components, preset_status],
            queue=False,
        )
        preset_load_event.then(
            change_emotion_mode,
            inputs=emotion_mode,
            outputs=[emotion_audio_group, emotion_vector_group, emotion_text_group, emotion_weight_group],
            queue=False,
        )
        delete_preset_button.click(
            delete_preset_event,
            inputs=preset_select,
            outputs=[preset_select, preset_status],
            queue=False,
        )
        generation_inputs = [
            prompt_audio,
            text,
            language,
            duration_factor,
            emotion_mode,
            emotion_audio,
            emotion_weight,
            emotion_text,
            random_emotion,
            dictionary_table,
            pronunciation_strict,
            quality_retry_count,
            quality_asr_backend,
            quality_asr_model,
            quality_asr_device,
            quality_threshold,
            *vector_controls,
            do_sample,
            temperature,
            top_p,
            top_k,
            num_beams,
            repetition_penalty,
            length_penalty,
            max_mel_tokens,
            seed,
            diffusion_steps,
            inference_cfg_rate,
            cfm_temperature,
            stream_preview,
            segmentation_mode,
            max_text_tokens,
            segment_silence_ms,
            pause_preset,
            comma_pause_ms,
            sentence_pause_ms,
            paragraph_pause_ms,
            text_normalization,
            target_duration_mode,
            target_duration_seconds,
            postprocess_preset,
            postprocess_strength,
        ]
        generation_outputs = [
            stream_audio,
            output_audio,
            candidate_audio_files,
            history,
            pronunciation_report,
            generation_performance,
            segment_rate_table,
            segment_rate_chart,
            segment_rate_select,
            segment_manifest_state,
        ]
        enqueue_single_button.click(
            enqueue_single_event,
            inputs=generation_inputs,
            outputs=[job_queue_table, queue_job_select, job_queue_status],
            queue=False,
        )

        def bind_generation(button):
            event = button.click(
                generate,
                inputs=generation_inputs,
                outputs=generation_outputs,
                concurrency_limit=1,
            )
            event.then(
                load_segment_artifacts_event,
                inputs=[segment_manifest_state, segment_rate_select],
                outputs=[
                    segment_original_audio,
                    segment_retry_audio,
                    segment_selected_audio,
                    segment_rate_status,
                ],
                queue=False,
            )
            event.then(
                refresh_candidate_workspace_event,
                inputs=candidate_audio_files,
                outputs=[
                    candidate_ab_select,
                    candidate_ab_audio,
                    candidate_ab_rating,
                    candidate_ab_note,
                    candidate_ab_status,
                ],
                queue=False,
            )
            event.then(
                refresh_history_event,
                inputs=history_refresh_inputs,
                outputs=history_refresh_outputs,
                queue=False,
            )
            event.then(
                sync_single_downloads_event,
                inputs=output_audio,
                outputs=[single_result_download, single_dock_download],
                queue=False,
            )
            return event

        generation_event = bind_generation(generate_button)
        candidate_ab_select.change(
            select_candidate_event,
            inputs=candidate_ab_select,
            outputs=[candidate_ab_audio, candidate_ab_rating, candidate_ab_note, candidate_ab_status],
            queue=False,
        )
        save_candidate_review_button.click(
            save_candidate_review_event,
            inputs=[candidate_ab_select, candidate_ab_rating, candidate_ab_note],
            outputs=candidate_ab_status,
            queue=False,
        )
        favorite_candidate_button.click(
            lambda candidate, rating, note: save_candidate_review_event(
                candidate, rating, note, True
            ),
            inputs=[candidate_ab_select, candidate_ab_rating, candidate_ab_note],
            outputs=candidate_ab_status,
            queue=False,
        )
        segment_rate_select.change(
            load_segment_artifacts_event,
            inputs=[segment_manifest_state, segment_rate_select],
            outputs=[
                segment_original_audio,
                segment_retry_audio,
                segment_selected_audio,
                segment_rate_status,
            ],
            queue=False,
        )
        redo_internal_segment_event_handle = redo_internal_segment_button.click(
            redo_internal_segment_event,
            inputs=[segment_manifest_state, segment_rate_select],
            outputs=[
                output_audio,
                segment_rate_table,
                segment_rate_chart,
                segment_rate_select,
                segment_original_audio,
                segment_retry_audio,
                segment_selected_audio,
                segment_rate_status,
            ],
            concurrency_limit=1,
        )
        redo_internal_segment_event_handle.then(
            sync_single_downloads_event,
            inputs=output_audio,
            outputs=[single_result_download, single_dock_download],
            queue=False,
        )
        stop_button.click(
            fn=generation_cancellation.stop,
            cancels=[generation_event],
            queue=False,
        )
        single_asr_button.click(
            asr_proofread_event,
            inputs=[
                output_audio,
                text,
                single_asr_language,
                single_asr_backend,
                single_asr_model,
                single_asr_device,
                single_asr_threshold,
            ],
            outputs=[
                single_asr_text,
                single_asr_status,
                single_asr_diff,
                single_asr_report,
                single_asr_waveform,
            ],
            concurrency_limit=1,
        )
        dialogue_common_inputs = [
            dialogue_type,
            dialogue_script,
            dialogue_default_role,
            dialogue_default_language,
            dialogue_preview,
            timeline_policy,
            fit_srt_slots,
            slot_duration_mode,
            fit_tolerance_ms,
            batch_gap_ms,
            dialogue_segmentation_mode,
            dialogue_max_text_tokens,
            dialogue_pause_preset,
            dialogue_comma_pause_ms,
            dialogue_sentence_pause_ms,
            dialogue_paragraph_pause_ms,
            dialogue_postprocess_preset,
            dialogue_postprocess_strength,
            dialogue_seed,
            dialogue_diffusion_steps,
            dialogue_inference_cfg_rate,
            dialogue_cfm_temperature,
            dialogue_asr_enabled,
            dialogue_asr_backend,
            dialogue_asr_model,
            dialogue_asr_device,
            dialogue_asr_threshold,
            dialogue_asr_retry_count,
            subtitle_timing_mode,
            subtitle_text_mode,
            subtitle_include_role,
        ]
        dialogue_outputs = [
            dialogue_output,
            dialogue_archive,
            dialogue_rewritten_srt,
            dialogue_report,
            history,
            dialogue_task_select,
            dialogue_task_status,
            dialogue_timeline_visual,
            dialogue_combined_download,
            dialogue_dock_progress,
        ]
        enqueue_dialogue_button.click(
            enqueue_dialogue_event,
            inputs=dialogue_common_inputs,
            outputs=[job_queue_table, queue_job_select, job_queue_status],
            queue=False,
        )
        refresh_dialogue_tasks_button.click(
            lambda: gr.update(choices=task_choices(output_dir)),
            outputs=dialogue_task_select,
            queue=False,
        )
        dialogue_task_select.change(
            load_dialogue_task_editor_event,
            inputs=dialogue_task_select,
            outputs=[
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                timeline_policy,
                dialogue_timeline_visual,
                dialogue_task_status,
                dialogue_report,
            ],
            queue=False,
        )
        export_dialogue_project_button.click(
            export_dialogue_project_event,
            inputs=dialogue_task_select,
            outputs=[dialogue_project_download, dialogue_task_status],
            queue=False,
        )
        import_dialogue_project_button.click(
            import_dialogue_project_event,
            inputs=[dialogue_project_import, project_voice_conflict],
            outputs=[
                dialogue_task_select,
                dialogue_type,
                dialogue_script,
                dialogue_default_role,
                dialogue_default_language,
                dialogue_preview,
                timeline_policy,
                dialogue_timeline_visual,
                dialogue_task_status,
                dialogue_report,
                voice_table,
                delete_voice_select,
                single_voice_select,
            ],
            queue=False,
        )
        dialogue_preview.select(
            select_timeline_row_event,
            inputs=dialogue_preview,
            outputs=[retry_dialogue_line_number, dialogue_task_status],
            queue=False,
        )
        dialogue_generation_event = generate_dialogue_button.click(
            generate_dialogue_event,
            inputs=[*dialogue_common_inputs, new_dialogue_task_state, no_force_line_state],
            outputs=dialogue_outputs,
            concurrency_limit=1,
        )
        resume_dialogue_event = resume_dialogue_task_button.click(
            generate_dialogue_event,
            inputs=[*dialogue_common_inputs, dialogue_task_select, no_force_line_state],
            outputs=dialogue_outputs,
            concurrency_limit=1,
        )
        retry_dialogue_event = retry_dialogue_line_button.click(
            generate_dialogue_event,
            inputs=[*dialogue_common_inputs, dialogue_task_select, retry_dialogue_line_number],
            outputs=dialogue_outputs,
            concurrency_limit=1,
        )
        rebuild_dialogue_event = rebuild_dialogue_timeline_button.click(
            rebuild_dialogue_timeline_event,
            inputs=[
                dialogue_task_select,
                dialogue_preview,
                timeline_policy,
                batch_gap_ms,
                subtitle_timing_mode,
                subtitle_text_mode,
                subtitle_include_role,
            ],
            outputs=dialogue_outputs,
            concurrency_limit=1,
        )
        for completed_dialogue_event in (
            dialogue_generation_event,
            resume_dialogue_event,
            retry_dialogue_event,
            rebuild_dialogue_event,
        ):
            completed_dialogue_event.then(
                refresh_history_event,
                inputs=history_refresh_inputs,
                outputs=history_refresh_outputs,
                queue=False,
            )
        stop_dialogue_button.click(
            fn=generation_cancellation.stop,
            cancels=[dialogue_generation_event, resume_dialogue_event, retry_dialogue_event, rebuild_dialogue_event],
            queue=False,
        )
        refresh_job_queue_button.click(
            refresh_job_queue_event,
            inputs=queue_job_select,
            outputs=[job_queue_table, queue_job_select, job_queue_status],
            queue=False,
        )
        retry_queue_job_button.click(
            retry_queue_job_event,
            inputs=queue_job_select,
            outputs=[job_queue_table, queue_job_select, job_queue_status],
            queue=False,
        )
        cancel_queue_job_button.click(
            cancel_queue_job_event,
            inputs=queue_job_select,
            outputs=[job_queue_table, queue_job_select, job_queue_status],
            queue=False,
        )
        run_job_queue = run_job_queue_button.click(
            run_job_queue_event,
            outputs=[job_queue_table, queue_job_select, job_queue_status, history],
            concurrency_limit=1,
        )
        run_job_queue.then(
            refresh_history_event,
            inputs=history_refresh_inputs,
            outputs=history_refresh_outputs,
            queue=False,
        )
        stop_job_queue_button.click(
            fn=generation_cancellation.stop,
            cancels=[run_job_queue],
            queue=False,
        )

    return demo


def main() -> None:
    args = parse_args()
    model_dir = Path(args.model_dir).resolve()
    output_dir = Path(args.output_dir).resolve()
    data_dir = Path(args.data_dir).resolve() if args.data_dir else output_dir.parent / "data"
    validate_model_dir(model_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    print(f">> T8star-Aix desktop model directory: {model_dir}", flush=True)
    print(f">> T8star-Aix desktop output directory: {output_dir}", flush=True)
    print(f">> T8star-Aix desktop data directory: {data_dir}", flush=True)
    print(f">> Official model revision: {OFFICIAL_MODEL_REVISION}", flush=True)
    policy = select_runtime_policy(
        args.bf16,
        args.qwen_emo,
        args.precision,
        args.reference_device,
    )
    if policy["vram_gb"] is not None:
        print(
            f">> CUDA VRAM: {policy['vram_gb']:.1f} GB | "
            f"low_vram={policy['low_vram']} | precision={policy['precision']} | "
            f"reference={policy['reference_device']} | qwen_emo={policy['use_qwen_emo']}",
            flush=True,
        )
    if args.bf16 and not policy["use_bf16"]:
        print(
            f">> Native BF16 is unavailable; using {policy['precision']}.",
            flush=True,
        )
    acceleration_device = f"cuda:{torch.cuda.current_device()}" if torch.cuda.is_available() else "cpu"
    capabilities = probe_acceleration(acceleration_device)
    acceleration = resolve_acceleration(args.acceleration, acceleration_device, capabilities)
    print(
        f">> Optional acceleration: requested={acceleration.requested} "
        f"effective={acceleration.effective} | {acceleration.reason}",
        flush=True,
    )

    coordinator = InferenceCoordinator()
    set_gpu_coordinator(coordinator)

    def load_tts(selection):
        model = IndexTTS2(
            cfg_path=str(model_dir / "config.yaml"),
            model_dir=str(model_dir),
            use_bf16=policy["use_bf16"],
            use_fp16=policy["use_fp16"],
            reference_device=policy["reference_device"],
            reuse_spk_cond_for_emo=args.reuse_spk_cond_for_emo,
            reference_cache_dir=str(data_dir / "reference_condition_cache"),
            reference_cache_namespace=(
                f"{OFFICIAL_MODEL_REVISION}:{policy['precision']}:"
                f"{policy['reference_device']}"
            ),
            use_qwen_emo=policy["use_qwen_emo"],
            **selection.constructor_kwargs(),
        )
        generation_cancellation.attach(model)
        return coordinator.guard_model(model)

    startup_fallback = ""
    displayed_acceleration = acceleration
    try:
        tts = load_tts(acceleration)
    except Exception as exc:
        if acceleration.effective == "off":
            raise
        traceback.print_exc()
        startup_fallback = (
            f"可选加速初始化失败：{describe_acceleration_failure(exc)}；"
            "已自动回退普通模式。"
        )
        displayed_acceleration = replace(
            acceleration,
            effective="off",
            use_cuda_kernel=False,
            use_torch_compile=False,
            use_accel=False,
            use_deepspeed=False,
            available=False,
            reason=startup_fallback,
        )
        print(">> " + startup_fallback, flush=True)
        acceleration = resolve_acceleration("off", acceleration_device, capabilities)
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        tts = load_tts(acceleration)
    diagnostic = format_acceleration_report(displayed_acceleration, capabilities)
    diagnostic_summary = format_acceleration_summary(
        displayed_acceleration,
        startup_fallback,
    )
    normal_acceleration = resolve_acceleration("off", acceleration_device, capabilities)
    fallback_factory = (
        (lambda: load_tts(normal_acceleration))
        if acceleration.effective != "off"
        else None
    )
    def model_factory():
        return load_tts(acceleration)

    lifecycle = DesktopModelLifecycle(tts, model_factory)
    demo = build_app(
        tts,
        output_dir,
        data_dir,
        args.verbose,
        diagnostic,
        diagnostic_summary,
        fallback_factory=fallback_factory,
        model_factory=model_factory,
        model_lifecycle=lifecycle,
    )
    demo.queue(max_size=20, default_concurrency_limit=1)
    api_key = str(os.environ.get("T8STAR_INDEXTTS_API_KEY") or "").strip()
    generated_key = False
    if len(api_key) < 16:
        api_key = secrets.token_urlsafe(32)
        generated_key = True
    desktop_version = str(
        os.environ.get("T8STAR_INDEXTTS_DESKTOP_VERSION") or "development"
    ).strip()
    api_service = DesktopTTSService(
        lifecycle,
        VoiceLibrary(data_dir),
        output_dir,
        coordinator,
        default_voice=args.api_default_voice,
        verbose=args.verbose,
        save_history=not args.api_no_history,
        history_writer=lambda item: append_history_best_effort(output_dir, item),
    )
    shutdown = ShutdownController()
    api_app = create_api_app(
        api_service,
        api_key=api_key,
        desktop_version=desktop_version,
        coordinator=coordinator,
        shutdown=shutdown,
        allow_origins=args.api_cors_origin,
    )
    confucius_gateway = ConfuciusDesktopGateway(data_dir, coordinator=coordinator)
    api_app.include_router(build_confucius_router(confucius_gateway))
    api_app.add_event_handler("shutdown", close_all_managers)
    application = gr.mount_gradio_app(
        api_app,
        demo,
        path="/",
        allowed_paths=[str(output_dir), str(data_dir)],
    )
    config = uvicorn.Config(
        WaitForGradioUpload(application),
        host=args.host,
        port=args.port,
        log_level="info" if args.verbose else "warning",
        access_log=args.verbose,
    )
    server = uvicorn.Server(config)
    shutdown.bind(lambda: setattr(server, "should_exit", True))
    print(f">> Local API: http://{args.host}:{args.port}/docs", flush=True)
    if generated_key:
        print(
            ">> Development API key (set T8STAR_INDEXTTS_API_KEY to persist it): "
            + api_key,
            flush=True,
        )
    server.run()


if __name__ == "__main__":
    main()
