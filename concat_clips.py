# -*- coding: utf-8 -*-
"""Join ordered replay clips in a directory or in clips/<subdir>.

auto, sync and the old audiofix switch all use the sample-aligned path.
Only --strategy reencode opts into a full video render and GPU detection.
Raw copy and remux remain available for diagnostics.
"""
from __future__ import annotations
import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List
from sync_merge import NO_WINDOW, merge_synced
from processing_limits import run_stage
from ui_language import tr

NAME_RE = re.compile(r"^clip_(\d+)_(\d+)(?:_(?:human|bot|mixed|action|活人|人机|混合))?\.mp4$", re.IGNORECASE)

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
        creationflags=NO_WINDOW,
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
    result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore',
                            creationflags=NO_WINDOW)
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
            quoted = p.resolve().as_posix().replace("'", "'\\''")
            f.write(f"file '{quoted}'\n")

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
            test_result = subprocess.run(test_cmd, capture_output=True, text=True, timeout=5,
                                         encoding='utf-8', errors='replace', creationflags=NO_WINDOW)
            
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


def normalize_each_then_concat_copy(
    ffmpeg: Path,
    files: List[Path],
    work_dir: Path,
    target_fps: int,
    encoder: str,
    is_gpu_encoder: bool,
    out_path: Path,
    workers: int = 1,
) -> Path:
    """
    If clips have mismatched stream parameters, concat demuxer may fail.
    Normalize each clip to a stable intermediate format, then concat copy.
    """
    norm_dir = work_dir / "_norm"
    norm_dir.mkdir(parents=True, exist_ok=True)

    v_args = vcodec_args_for(encoder, is_gpu_encoder)
    def normalize(item):
        i, src = item
        dst = norm_dir / f"{i:06d}_{src.stem}.mp4"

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

        return dst

    norm_files = run_stage("encode", normalize, enumerate(files, 1), workers=workers)
    list_norm = work_dir / "_ffmpeg_concat_list_norm.txt"
    write_concat_list(list_norm, norm_files)
    # concat demuxer 对音频流的逐文件偏移会缓慢漂移（实测约 16ms/段，单向累积），
    # 最终拼接视频保持 copy、音频重编码并用 async=1 拉合边界缝隙
    concat_video_copy_audio_reencode(ffmpeg, list_norm, out_path)
    return out_path


def _manual_merge(args, ffmpeg, ffprobe, files, target_dir, out_path):
    # Do not leave a second, full rendered set on disk by default. Existing
    # _norm / _fixed directories belong to earlier runs and are left alone.
    with tempfile.TemporaryDirectory(prefix=".merge-", dir=out_path.parent) as tmp:
        work = target_dir if args.keep_temp else Path(tmp)
        movie = Path(tmp) / ("joined" + out_path.suffix)
        if args.strategy == "reencode":
            meta = ffprobe_json(ffprobe, files[0])
            video = next((s for s in meta.get("streams", []) if s.get("codec_type") == "video"), {})
            fps = args.fps if args.fps > 0 else pick_target_fps_from_first(video)
            encoder, gpu = detect_gpu_encoder(ffmpeg, use_cpu_only=args.cpu_only)
            normalize_each_then_concat_copy(ffmpeg, files, work, fps, encoder, gpu, movie, workers=args.workers)
        else:
            print(tr("[Warn] Raw joins may drift at cut points. Use --strategy sync to align them.",
                     "[警告] 原样拼接可能在切点处产生音画漂移。使用 --strategy sync 可自动对齐。"))
            if args.strategy == "copy":
                listing = work / "_ffmpeg_concat_list.txt"
                write_concat_list(listing, files)
                concat_copy(ffmpeg, listing, movie)
            else:
                concat_after_remux(ffmpeg, files, work, movie)
        if not movie.is_file() or not movie.stat().st_size:
            raise ValueError(tr("No output file was created.", "未生成输出文件。"))
        movie.replace(out_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sub", help="Subfolder under clips/ (equivalent to --dir clips/<sub>)")
    ap.add_argument("--dir", help="Directory containing the MP4 clips")
    ap.add_argument("--out", default="clips_all.mp4", help="Output filename (default: clips_all.mp4)")
    ap.add_argument("--strategy", default="auto", choices=["auto", "sync", "copy", "remux", "audiofix", "reencode"],
                    help="auto/sync/audiofix repair cut boundaries, reencode renders all frames, copy/remux are raw")
    ap.add_argument("--fps", type=int, default=0, help="Target frame rate for re-encoding (0 = auto, typically 30 or 60)")
    ap.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    ap.add_argument("--cpu-only", action="store_true", help="Use CPU encoding even when a GPU is available")
    ap.add_argument("--keep-temp", action="store_true", help="Keep intermediate folders such as _fixed and _norm")
    args = ap.parse_args()

    root = Path.cwd()
    # Prefer local bin (same idea as your existing script)
    ffmpeg = which_or_local(root, "bin/ffmpeg.exe") or which_or_local(root, "bin/ffmpeg")
    ffprobe = which_or_local(root, "bin/ffprobe.exe") or which_or_local(root, "bin/ffprobe")

    if not ffmpeg or not ffmpeg.is_file():
        eprint(tr("[Error] FFmpeg not found. Put it in bin/ or add it to PATH.",
                  "[Error] 找不到 FFmpeg，请将其放入 bin/ 或添加到 PATH。"))
        sys.exit(1)
    if not ffprobe or not ffprobe.is_file():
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

    out_path = (target_dir / args.out).absolute()
    if out_path.is_symlink() or out_path.resolve() in {p.resolve() for p in files}:
        eprint(tr("[Error] The output must not replace an input clip.", "[错误] 输出路径不能覆盖原始片段。"))
        sys.exit(1)

    timing = {}
    try:
        if args.strategy in ("auto", "sync", "audiofix"):
            merge_synced(files, out_path, ffmpeg=ffmpeg, ffprobe=ffprobe, timing=timing)
        else:
            _manual_merge(args, ffmpeg, ffprobe, files, target_dir, out_path)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        eprint(tr(f"[Error] Could not merge clips: {exc}", f"[错误] 片段合并失败。{exc}"))
        if args.strategy in ("auto", "sync", "audiofix"):
            eprint(tr("For incompatible cuts, --strategy reencode explicitly renders the full video.",
                      "如片段格式不兼容，可手动指定 --strategy reencode 重新编码整片。"))
        sys.exit(1)

    if not out_path.is_file():
        eprint(tr("[Error] No output file was created.", "[错误] 未生成输出文件。"))
        sys.exit(2)
    if (target_dir / "clip_index.json").is_file():
        from clip_catalog import catalog
        catalog(target_dir, movie=out_path, timing=timing, write=True, files=files)
    print(tr("[OK] Output file:", "[成功] 合并完成，输出文件"), out_path)
    print(tr("[OK] Size in bytes:", "[成功] 文件大小（字节）"), out_path.stat().st_size)


if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    main()
