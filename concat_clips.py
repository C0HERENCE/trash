# smart_concat.py
# -*- coding: utf-8 -*-
"""
Fast & robust concat for lots of mp4 clips (B站更稳的"能copy就copy"策略)

Folder layout (same as your existing script):
  <cwd>/
    bin/ffmpeg(.exe), bin/ffprobe(.exe)   (optional, otherwise use PATH)
    clips/<subdir>/*.mp4
    clip_<ts>_<num>[_活人|_人机|_混合].mp4  (sorted by ts then num)

Strategy (default: auto):
  1) If all clips look perfectly compatible + no timestamp anomalies -> concat demuxer + -c copy  (fastest)
  2) Else -> remux each clip (genpts/avoid_negative_ts/reset_timestamps) then concat -c copy     (still fast)
  3) Else -> concat, keep video copy, re-encode audio (48k + async)                             (fast)
  4) Else -> re-encode (CFR + rebuild PTS by frame/sample index)                                (slowest but most stable)

Usage:
  python smart_concat.py --sub my_subdir
  python smart_concat.py --dir clips/my_subdir
  python smart_concat.py --dir clips/my_subdir --strategy auto --fps 60
  python smart_concat.py --dir clips/my_subdir --strategy copy
"""

from __future__ import annotations
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List
from ui_language import tr

NAME_RE = re.compile(r"^clip_(\d+)_(\d+)(?:_(?:human|bot|mixed|action|活人|人机|混合))?\.mp4$", re.IGNORECASE)

WARN_PATTERNS = [
    "Non-monotonous DTS",
    "non monotonically increasing dts",
    "Application provided invalid",
    "timestamp discontinuity",
    "Invalid DTS",
    "Invalid PTS",
    "dts <",
    "pts <",
    "Queue input is backward in time",
    "corrupt",
    "error while decoding",
]

# ---------------------------
# Util
# ---------------------------

def eprint(*a):
    print(*a, file=sys.stderr)

def run_capture(cmd: List[str]) -> str:
    p = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    return p.stdout or ""

def run_check(cmd: List[str], desc: str = ""):
    print("\n" + "=" * 100)
    if desc:
        print("[Run]", desc)
    print("[Cmd]", " ".join(str(x) for x in cmd))
    print("=" * 100)
    result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if result.returncode != 0:
        print(tr("[Error] FFmpeg failed with exit code", "[Error] FFmpeg 执行失败，退出码"), result.returncode)
        if result.stderr:
            print(tr("[Error] FFmpeg output:", "[Error] FFmpeg 输出"))
            print(result.stderr[:2000])  # 只打印前2000字符避免太长
        raise subprocess.CalledProcessError(result.returncode, cmd)
    if result.stderr:
        # 打印警告信息
        print(tr("[Warn] FFmpeg warnings:", "[Warn] FFmpeg 警告"))
        print(result.stderr[:1000])

def which_or_local(root: Path, rel: str) -> Optional[Path]:
    # Try local first: <root>/<rel>
    p = root / rel
    if p.exists():
        return p
    # Try PATH
    path = shutil.which(Path(rel).stem)  # "ffmpeg.exe" -> "ffmpeg"
    if path:
        return Path(path)
    return None

def sort_key(p: Path) -> Optional[Tuple[int,int,str]]:
    m = NAME_RE.match(p.name)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), p.name)

def collect_clips(target_dir: Path):
    files = [p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"]
    manifest = target_dir / "replay_clips.json"
    selected = None
    if manifest.exists():
        names = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(tr("Invalid replay clip manifest.", "回放片段清单格式无效。"))
        selected = set(names)
    matched, ignored = [], []
    for path in files:
        if sort_key(path) is None or (selected is not None and path.name not in selected):
            ignored.append(path.name)
        else:
            matched.append(path)
    if selected is not None and len(matched) != len(selected):
        raise ValueError(tr("Some clips in the manifest are missing or have invalid names. Download the replay again.",
                            "清单中的部分片段缺失或文件名无效，请重新下载回放。"))
    return sorted(matched, key=sort_key), ignored

def write_concat_list(list_path: Path, files: List[Path]):
    with list_path.open("w", encoding="utf-8", newline="\n") as f:
        for p in files:
            f.write(f"file '{p.resolve().as_posix()}'\n")

def safe_float(x: Any) -> Optional[float]:
    try:
        if x is None:
            return None
        return float(x)
    except:
        return None

def parse_ratio(r: str) -> Optional[float]:
    # "60000/1001", "30/1"
    if not r or r == "0/0":
        return None
    if "/" in r:
        a, b = r.split("/", 1)
        try:
            a = float(a); b = float(b)
            if b == 0:
                return None
            return a / b
        except:
            return None
    try:
        return float(r)
    except:
        return None

# ---------------------------
# Metadata / checks
# ---------------------------

@dataclass
class ClipInfo:
    path: Path
    v_sig: Dict[str, Any]
    a_sig: Dict[str, Any]
    start_time: Optional[float]
    vfr_suspect: bool
    ffmpeg_warn: bool

def ffprobe_json(ffprobe: Path, clip: Path) -> Dict[str, Any]:
    cmd = [
        str(ffprobe),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(clip),
    ]
    out = run_capture(cmd)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        # Sometimes ffprobe prints nothing if file is broken
        return {}

def extract_signatures(meta: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[float], bool]:
    fmt = meta.get("format", {}) if isinstance(meta, dict) else {}
    start_time = safe_float(fmt.get("start_time"))
    v_sig: Dict[str, Any] = {}
    a_sig: Dict[str, Any] = {}
    vfr_suspect = False

    streams = meta.get("streams", []) if isinstance(meta, dict) else []
    v = None
    a = None
    for s in streams:
        if not isinstance(s, dict):
            continue
        if s.get("codec_type") == "video" and v is None:
            v = s
        if s.get("codec_type") == "audio" and a is None:
            a = s

    if v:
        # signature fields that must match for concat demuxer + copy
        v_sig = {
            "codec_name": v.get("codec_name"),
            "profile": v.get("profile"),
            "level": v.get("level"),
            "width": v.get("width"),
            "height": v.get("height"),
            "pix_fmt": v.get("pix_fmt"),
            "field_order": v.get("field_order"),
            "sar": v.get("sample_aspect_ratio"),
            "color_range": v.get("color_range"),
            "color_space": v.get("color_space"),
            "color_transfer": v.get("color_transfer"),
            "color_primaries": v.get("color_primaries"),
            "time_base": v.get("time_base"),
            "r_frame_rate": v.get("r_frame_rate"),
            "avg_frame_rate": v.get("avg_frame_rate"),
        }
        r = parse_ratio(str(v.get("r_frame_rate") or ""))
        avg = parse_ratio(str(v.get("avg_frame_rate") or ""))
        # Heuristic: r and avg differ a lot -> VFR suspect
        if r and avg and r > 0 and avg > 0:
            if abs(r - avg) / max(r, avg) > 0.02:  # >2% difference
                vfr_suspect = True

    if a:
        a_sig = {
            "codec_name": a.get("codec_name"),
            "sample_rate": a.get("sample_rate"),
            "channels": a.get("channels"),
            "channel_layout": a.get("channel_layout"),
            "time_base": a.get("time_base"),
        }

    return v_sig, a_sig, start_time, vfr_suspect

def ffmpeg_warning_check(ffmpeg: Path, clip: Path) -> bool:
    # Fast-ish: remux to null (no decode), but still catches many DTS/PTS/discontinuity warnings.
    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel", "warning",
        "-fflags", "+genpts",
        "-i", str(clip),
        "-map", "0",
        "-c", "copy",
        "-f", "null",
        "-",
    ]
    out = run_capture(cmd)
    out_lower = out.lower()
    for p in WARN_PATTERNS:
        if p.lower() in out_lower:
            return True
    return False

def pick_target_fps_from_first(v_sig: Dict[str, Any]) -> int:
    # Prefer r_frame_rate, else avg_frame_rate
    r = parse_ratio(str(v_sig.get("r_frame_rate") or ""))
    avg = parse_ratio(str(v_sig.get("avg_frame_rate") or ""))
    fps = r or avg
    if fps is None:
        return 60
    if fps >= 50:
        return 60
    if fps >= 27:
        return 30
    return 24

def detect_gpu_encoder(ffmpeg: Path, use_cpu_only: bool = False) -> Tuple[str, bool]:
    """
    Return (video_encoder_name, is_gpu_encoder)
    """
    if use_cpu_only:
        print(tr("[Info] CPU encoding requested. Skipping GPU detection.", "[Info] 已指定 CPU 编码，跳过 GPU 检测。"))
        return "libx264", False
    
    # 先测试ffmpeg是否支持GPU编码器
    out = run_capture([str(ffmpeg), "-hide_banner", "-encoders"])
    
    # 检测顺序：NVIDIA -> Intel -> AMD -> CPU
    gpu_encoders = [
        ("h264_nvenc", "NVIDIA GPU"),
        ("hevc_nvenc", "NVIDIA GPU"),
        ("h264_qsv", "Intel GPU"),
        ("hevc_qsv", "Intel GPU"),
        ("h264_amf", "AMD GPU"),
        ("hevc_amf", "AMD GPU"),
    ]
    
    for encoder, gpu_type in gpu_encoders:
        # 检查编码器是否存在
        if f" {encoder} " in out or f"\n{encoder} " in out:
            print(tr(f"[Info] Detected {gpu_type} encoder: {encoder}", f"[Info] 检测到 {gpu_type} 编码器 {encoder}"))
            
            # 简单测试编码器是否可用
            test_cmd = [str(ffmpeg), "-hide_banner", "-f", "lavfi", "-i", "testsrc=duration=1:size=640x480:rate=30",
                       "-c:v", encoder, "-t", "0.1", "-f", "null", "-"]
            test_result = subprocess.run(test_cmd, capture_output=True, text=True, timeout=5)
            
            if test_result.returncode == 0:
                print(tr(f"[Info] Encoder {encoder} is available.", f"[Info] 编码器 {encoder} 可用。"))
                return encoder, True
            else:
                print(tr(f"[Warn] Encoder {encoder} failed its test. Falling back to CPU encoding.",
                         f"[Warn] 编码器 {encoder} 未通过测试，回退到 CPU 编码。"))
                print(tr(f"[Warn] Error: {test_result.stderr[:200] if test_result.stderr else 'Unknown error'}",
                         f"[Warn] 错误信息 {test_result.stderr[:200] if test_result.stderr else '未知错误'}"))
    
    print(tr("[Info] No usable GPU encoder found. Using libx264 on the CPU.",
             "[Info] 没有可用的 GPU 编码器，改用 CPU 运行 libx264。"))
    return "libx264", False

def vcodec_args_for(encoder: str, is_gpu: bool = True) -> List[str]:
    """
    Reasonable quality/speed defaults
    is_gpu: 是否为GPU编码器（用于调整参数）
    """
    # GPU编码器参数 - 简化版，避免复杂参数
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", "19", "-pix_fmt", "yuv420p"]
    elif encoder == "hevc_nvenc":
        return ["-c:v", "hevc_nvenc", "-preset", "p5", "-cq", "19", "-pix_fmt", "yuv420p"]
    elif encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "20", "-pix_fmt", "yuv420p"]
    elif encoder == "hevc_qsv":
        return ["-c:v", "hevc_qsv", "-preset", "medium", "-global_quality", "20", "-pix_fmt", "yuv420p"]
    elif encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "balanced", "-pix_fmt", "yuv420p"]
    elif encoder == "hevc_amf":
        return ["-c:v", "hevc_amf", "-quality", "balanced", "-pix_fmt", "yuv420p"]
    
    # CPU编码器参数（libx264/libx265）
    if encoder in ["libx264", "libx265"]:
        preset = "veryfast"
        # 如果没有GPU，使用更快的预设
        if not is_gpu:
            preset = "ultrafast" if encoder == "libx264" else "veryfast"
        
        crf_q = "20" if is_gpu else "22"  # CPU编码时稍微降低质量以加快速度
        
        if encoder == "libx264":
            return ["-c:v", "libx264", "-preset", preset, "-crf", crf_q, "-pix_fmt", "yuv420p"]
        else:  # libx265
            return ["-c:v", "libx265", "-preset", preset, "-crf", crf_q, "-pix_fmt", "yuv420p"]
    
    # 默认使用libx264
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]

# ---------------------------
# Actions
# ---------------------------

def concat_copy(ffmpeg: Path, list_file: Path, out_path: Path):
    cmd = [
        str(ffmpeg),
        "-y", "-hide_banner", "-loglevel", "info",
        "-fflags", "+genpts",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
        "-avoid_negative_ts", "make_zero",
        "-c", "copy",
        str(out_path),
    ]
    run_check(cmd, tr("Join clips without re-encoding", "直接合并片段，保留原编码"))

def remux_one(ffmpeg: Path, src: Path, dst: Path):
    cmd = [
        str(ffmpeg),
        "-y", "-hide_banner", "-loglevel", "info",
        "-fflags", "+genpts+igndts",
        "-i", str(src),
        "-map", "0",
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
        "-reset_timestamps", "1",
        # 不要用 0，留一点交错空间更稳
        "-max_interleave_delta", "1M",
        str(dst),
    ]
    run_check(cmd, tr(f"Remux timestamps: {src.name} -> {dst.name}", f"重新封装修正时间戳 {src.name} -> {dst.name}"))

def concat_after_remux(ffmpeg: Path, files: List[Path], work_dir: Path, out_path: Path) -> Path:
    fixed_dir = work_dir / "_fixed"
    fixed_dir.mkdir(parents=True, exist_ok=True)
    fixed_files: List[Path] = []
    for i, src in enumerate(files, 1):
        dst = fixed_dir / (src.stem + ".mkv")
        fixed_files.append(dst)
        remux_one(ffmpeg, src, dst)

    list_fixed = work_dir / "_ffmpeg_concat_list_fixed.txt"
    write_concat_list(list_fixed, fixed_files)
    concat_copy(ffmpeg, list_fixed, out_path)
    return out_path

def concat_video_copy_audio_reencode(ffmpeg: Path, list_file: Path, out_path: Path):
    cmd = [
        str(ffmpeg),
        "-y", "-hide_banner", "-loglevel", "info",
        "-fflags", "+genpts+igndts",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
        "-avoid_negative_ts", "make_zero",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k",
        "-ar", "48000",
        "-af", "aresample=async=1:first_pts=0:min_hard_comp=0.01",
        "-max_interleave_delta", "1M",
        "-movflags", "+faststart",
        str(out_path),
    ]
    run_check(cmd, tr("Copy video and re-encode audio", "保留视频流，重新编码音频"))


def reencode_rebuild_pts_onepass(
    ffmpeg: Path,
    list_file: Path,
    out_path: Path,
    target_fps: int,
    encoder: str,
    is_gpu_encoder: bool,
):
    # Key: rebuild PTS with frame index / sample index (more robust than PTS-STARTPTS)
    v_args = vcodec_args_for(encoder, is_gpu_encoder)
    
    # 基本命令
    cmd = [
        str(ffmpeg),
        "-y", "-hide_banner", "-loglevel", "info",
        "-fflags", "+genpts+igndts",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
    ]
    
    # 添加filter
    if is_gpu_encoder and ("nvenc" in encoder):
        # NVIDIA GPU编码，使用简单filter链
        cmd.extend([
            "-vf", f"fps={target_fps},setpts=N/({target_fps}*TB)",
            "-vsync", "cfr",
        ])
    else:
        # CPU编码或其他GPU编码
        cmd.extend([
            "-vf", f"fps={target_fps},setpts=N/({target_fps}*TB)",
            "-vsync", "cfr",
        ])
    
    # 添加音频处理和编码参数
    cmd.extend([
        "-af", "aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB",
        "-ar", "48000",
        "-max_interleave_delta", "1M",
        *v_args,
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out_path),
    ])
    
    run_check(cmd, tr(f"Re-encode and rebuild timestamps at {target_fps} fps with {encoder}",
                      f"使用 {encoder} 按 {target_fps} fps 重新编码并重建时间戳"))

def normalize_each_then_concat_copy(
    ffmpeg: Path,
    files: List[Path],
    work_dir: Path,
    target_fps: int,
    encoder: str,
    is_gpu_encoder: bool,
    out_path: Path,
) -> Path:
    """
    If clips have mismatched stream parameters, concat demuxer may fail.
    Normalize each clip to a stable intermediate format, then concat copy.
    """
    norm_dir = work_dir / "_norm"
    norm_dir.mkdir(parents=True, exist_ok=True)

    v_args = vcodec_args_for(encoder, is_gpu_encoder)
    norm_files: List[Path] = []
    for i, src in enumerate(files, 1):
        dst = norm_dir / (src.stem + ".mp4")
        norm_files.append(dst)

        cmd = [
            str(ffmpeg),
            "-y", "-hide_banner", "-loglevel", "info",
            "-fflags", "+genpts+igndts",
            "-i", str(src),
            "-vf", f"fps={target_fps},setpts=N/({target_fps}*TB)",
            "-vsync", "cfr",
            "-af", "aresample=48000:async=1:first_pts=0,asetpts=N/SR/TB",
            "-ar", "48000",
            "-max_interleave_delta", "1M",
            *v_args,
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(dst),
        ]
        
        run_check(cmd, tr(f"normalize ({i}/{len(files)}): {src.name} -> {dst.name}",
                          f"统一片段格式（{i}/{len(files)}） {src.name} -> {dst.name}"))

    list_norm = work_dir / "_ffmpeg_concat_list_norm.txt"
    write_concat_list(list_norm, norm_files)
    # concat demuxer 对音频流的逐文件偏移会缓慢漂移（实测约 16ms/段，单向累积），
    # 最终拼接视频保持 copy、音频重编码并用 async=1 拉合边界缝隙
    concat_video_copy_audio_reencode(ffmpeg, list_norm, out_path)
    return out_path

# ---------------------------
# Decision
# ---------------------------

def signatures_equal(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return a == b

def decide_strategy(clips: List[ClipInfo]) -> Tuple[str, List[str]]:
    """
    Return (strategy, reasons)
    strategy in: copy, remux, audiofix, reencode_onepass
    """
    reasons: List[str] = []
    if not clips:
        return ("copy", [tr("no clips?", "没有片段。")])

    base_v = clips[0].v_sig
    base_a = clips[0].a_sig

    all_v_equal = all(signatures_equal(c.v_sig, base_v) for c in clips)
    all_a_equal = all(signatures_equal(c.a_sig, base_a) for c in clips)
    any_vfr = any(c.vfr_suspect for c in clips)
    any_warn = any(c.ffmpeg_warn for c in clips)
    any_start_weird = any((c.start_time is not None and c.start_time < -0.001) for c in clips)

    if not all_v_equal or not all_a_equal:
        reasons.append(tr("The clips have different encoding settings. Direct stream copying may fail.",
                          "片段的编码参数不一致，直接复制音视频流可能失败。"))
        reasons.append(tr("Re-encode the clips and rebuild timestamps. Normalize each clip if needed.",
                          "重新编码并重建时间戳，必要时逐段统一格式。"))
        return ("reencode", reasons)

    if any_vfr:
        reasons.append(tr("The average and nominal frame rates differ. The clips may use a variable frame rate.",
                          "平均帧率与标称帧率不同，片段可能使用可变帧率。"))
        reasons.append(tr("Re-encode at a constant frame rate and rebuild timestamps to keep audio in sync.",
                          "按固定帧率重新编码并重建时间戳，保持音画同步。"))
        return ("reencode_onepass", reasons)

    if any_warn or any_start_weird:
        if any_warn:
            reasons.append(tr("FFmpeg detected timestamp or demuxing warnings during the remux check.",
                              "FFmpeg 在重新封装检查中报告了时间戳或解封装警告。"))
        if any_start_weird:
            reasons.append(tr("Some clips have a negative start time.", "部分片段的起始时间为负值。"))
        reasons.append(tr("Remux to correct timestamps before joining the clips.", "先重新封装修正时间戳，再合并片段。"))
        return ("remux", reasons)

    reasons.append(tr("All clips have matching settings and consistent timestamps.", "所有片段的编码参数一致，时间戳正常。"))
    reasons.append(tr("Join the clips by copying the streams.", "直接复制音视频流合并片段。"))
    return ("copy", reasons)

# ---------------------------
# Main
# ---------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sub", help="Subfolder under clips/ (equivalent to --dir clips/<sub>)")
    ap.add_argument("--dir", help="Directory containing the MP4 clips")
    ap.add_argument("--out", default="clips_all.mp4", help="Output filename (default: clips_all.mp4)")
    ap.add_argument("--strategy", default="auto", choices=["auto", "copy", "remux", "audiofix", "reencode"],
                    help="Merge method: auto, copy, remux, audiofix or reencode")
    ap.add_argument("--fps", type=int, default=0, help="Target frame rate for re-encoding (0 = auto, typically 30 or 60)")
    ap.add_argument("--cpu-only", action="store_true", help="Use CPU encoding even when a GPU is available")
    ap.add_argument("--keep-temp", action="store_true", help="Keep intermediate folders such as _fixed and _norm")
    args = ap.parse_args()

    root = Path.cwd()
    # Prefer local bin (same idea as your existing script)
    ffmpeg = which_or_local(root, "bin/ffmpeg.exe") or which_or_local(root, "bin/ffmpeg") or Path(shutil.which("ffmpeg") or "")
    ffprobe = which_or_local(root, "bin/ffprobe.exe") or which_or_local(root, "bin/ffprobe") or Path(shutil.which("ffprobe") or "")

    if not ffmpeg or not str(ffmpeg):
        eprint(tr("[Error] FFmpeg not found. Put it in bin/ or add it to PATH.",
                  "[Error] 找不到 FFmpeg，请将其放入 bin/ 或添加到 PATH。"))
        sys.exit(1)
    if not ffprobe or not str(ffprobe):
        eprint(tr("[Error] FFprobe not found. Put it in bin/ or add it to PATH.",
                  "[Error] 找不到 FFprobe，请将其放入 bin/ 或添加到 PATH。"))
        sys.exit(1)

    ffmpeg = ffmpeg.resolve()
    ffprobe = ffprobe.resolve()

    if args.dir:
        target_dir = Path(args.dir)
    else:
        if not args.sub:
            # interactive fallback
            sub = input(tr("Enter the subfolder name under clips/: ", "请输入 clips/ 下的子目录名 > ")).strip()
        else:
            sub = args.sub.strip()
        if not sub:
            eprint(tr("[Error] Enter a subfolder name.", "[Error] 请输入子目录名。"))
            sys.exit(1)
        target_dir = root / "clips" / sub

    if not target_dir.exists():
        eprint(tr(f"[Error] Directory not found: {target_dir}", f"[Error] 找不到目录 {target_dir}"))
        sys.exit(1)

    # Collect + sort clips
    try:
        files, ignored = collect_clips(target_dir)
    except (OSError, ValueError) as exc:
        eprint(tr(f"[Error] Could not read the clip manifest: {exc}", f"[Error] 无法读取片段清单。{exc}"))
        sys.exit(1)

    print("[Info] ffmpeg:", ffmpeg)
    print("[Info] ffprobe:", ffprobe)
    print(tr("[Info] target_dir:", "[Info] 目标目录"), target_dir)
    print(tr("[Info] mp4 total:", "[Info] MP4 总数"), len(files) + len(ignored),
          tr(" matched:", " 匹配"), len(files), tr(" ignored:", " 忽略"), len(ignored))
    if ignored:
        print(tr("[Warn] ignored examples:", "[Warn] 已忽略的文件示例"), ignored[:10])
    if not files:
        eprint(tr("[Error] No eligible replay clips to merge.", "[Error] 没有符合条件的回放片段可供合并。"))
        sys.exit(1)

    out_path = (target_dir / args.out).resolve()
    list_file = (target_dir / "_ffmpeg_concat_list.txt").resolve()
    write_concat_list(list_file, files)

    # Analyze clips (fast)
    clips: List[ClipInfo] = []
    print(tr("\n[Info] Checking the clips with FFprobe and a quick remux test...",
             "\n[Info] 正在用 FFprobe 检查片段，并快速测试重新封装…"))
    for i, f in enumerate(files, 1):
        meta = ffprobe_json(ffprobe, f)
        v_sig, a_sig, start_time, vfr = extract_signatures(meta)
        warn = ffmpeg_warning_check(ffmpeg, f)
        clips.append(ClipInfo(
            path=f,
            v_sig=v_sig,
            a_sig=a_sig,
            start_time=start_time,
            vfr_suspect=vfr,
            ffmpeg_warn=warn,
        ))
        # concise progress
        if i <= 3 or i == len(files):
            print(f"  [{i}/{len(files)}] {f.name}  vfr={vfr} warn={warn} start={start_time}")

    # Decide
    if args.strategy == "auto":
        strategy, reasons = decide_strategy(clips)
    else:
        strategy = args.strategy
        reasons = [tr(f"Requested merge method: {strategy}", f"已指定合并方式 {strategy}")]

    print("\n" + "-" * 100)
    print(tr("[Decision] strategy =", "[Decision] 合并策略 ="), strategy)
    for r in reasons:
        print(" -", r)
    print("-" * 100 + "\n")

    # Choose fps/encoder if needed
    base_v = clips[0].v_sig
    target_fps = args.fps if args.fps and args.fps > 0 else pick_target_fps_from_first(base_v)
    
    # 检测GPU编码器，支持强制使用CPU
    encoder, is_gpu_encoder = detect_gpu_encoder(ffmpeg, use_cpu_only=args.cpu_only)
    
    print(tr(f"[Info] Encoder: {encoder} ({'GPU' if is_gpu_encoder else 'CPU'})",
             f"[Info] 编码器 {encoder} ({'GPU' if is_gpu_encoder else 'CPU'})"))
    print(tr(f"[Info] Target frame rate: {target_fps} fps", f"[Info] 目标帧率 {target_fps} fps"))

    # Execute
    try:
        if strategy == "copy":
            concat_copy(ffmpeg, list_file, out_path)

        elif strategy == "remux":
            concat_after_remux(ffmpeg, files, target_dir, out_path)

        elif strategy == "audiofix":
            # Requires stream parameters to be compatible across segments; if not, normalize first
            all_v_equal = all(clips[i].v_sig == clips[0].v_sig for i in range(len(clips)))
            all_a_equal = all(clips[i].a_sig == clips[0].a_sig for i in range(len(clips)))
            if not (all_v_equal and all_a_equal):
                print(tr("[Warn] Stream settings differ. Normalizing each clip before merging.",
                         "[Warn] 音视频流参数不一致，将先逐段统一格式再合并。"))
                normalize_each_then_concat_copy(ffmpeg, files, target_dir, target_fps, encoder, is_gpu_encoder, out_path)
            else:
                concat_video_copy_audio_reencode(ffmpeg, list_file, out_path)

        elif strategy in ("reencode", "reencode_onepass"):
            # 逐段重编码再 concat copy：HLS copy 切出的片段带有每流不等长的隐藏负时间戳预滚
            # （视频约 -1~-2s、音频约 -0.7s），一次性 concat 会在每个边界错位音频。
            # 逐段独立重编码可洗掉预滚并使各段音视频时长严格一致。
            normalize_each_then_concat_copy(ffmpeg, files, target_dir, target_fps, encoder, is_gpu_encoder, out_path)

        else:
            eprint(tr("[Error] Unknown strategy:", "[Error] 未知合并策略"), strategy)
            sys.exit(2)

    except subprocess.CalledProcessError as e:
        eprint(tr(f"\n[Error] FFmpeg exited with code {e.returncode}.", f"\n[Error] FFmpeg 退出码为 {e.returncode}。"))
        if e.returncode == 4294967274:
            eprint(tr("[Error] Code 4294967274 (-22) usually means an invalid argument.",
                      "[Error] 退出码 4294967274 (-22) 通常表示参数无效。"))
            eprint(tr("[Error] Suggested fixes", "[Error] 建议尝试以下方法"))
            eprint(tr("[Error] 1. Use --cpu-only to force CPU encoding.", "[Error] 1. 使用 --cpu-only 强制用 CPU 编码。"))
            eprint(tr("[Error] 2. Try --strategy remux.", "[Error] 2. 尝试使用 --strategy remux 重新封装。"))
            eprint(tr("[Error] 3. Check that your GPU driver and FFmpeg support hardware encoding.",
                      "[Error] 3. 检查显卡驱动和 FFmpeg 是否支持硬件编码。"))
        sys.exit(e.returncode)

    if out_path.exists():
        print(tr("\n[OK] Output file:", "\n[OK] 合并完成，输出文件"), out_path)
        print(tr("[OK] Size in bytes:", "[OK] 文件大小（字节）"), out_path.stat().st_size)
        print(tr(f"[Tip] Encoder: {encoder} ({'GPU' if is_gpu_encoder else 'CPU'})",
                 f"[Tip] 编码器 {encoder} ({'GPU' if is_gpu_encoder else 'CPU'})"))
        print(tr("[Tip] If audio drifts out of sync after uploading to Bilibili, use --strategy reencode to rebuild timestamps.",
                 "[Tip] 如果上传到 B 站后出现音画不同步，可使用 --strategy reencode 重建时间戳。"))
    else:
        eprint(tr("\n[Error] No output file was created:", "\n[Error] 未生成输出文件"), out_path)
        sys.exit(2)

    # Cleanup (optional)
    if not args.keep_temp:
        # Conservative: only remove temp dirs we created
        for d in ["_fixed", "_norm"]:
            p = target_dir / d
            if p.exists() and p.is_dir():
                # don't delete automatically if user might want to inspect logs/files
                pass

if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    main()
