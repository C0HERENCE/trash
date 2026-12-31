import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from bilibili_api import sync, video_uploader

import alert

from bilibili.bili_auth import (
    BILI_LOGIN_INFO,
    cookie_str_from_credential,
    load_credential,
    refresh_credential,
    save_credential,
    write_cookie_file,
)
from bilibili import bili_login
from bilibili.replay_section import add_replay
from bili_replay_min import init, get_replay_list
from clip_labels import CLIP_MODES, LEGACY_REPLAY_SUFFIXES, REPLAY_SUFFIXES
from g4p_battles import g4p_login
from main import HighlightPipelineError, run_highlight_pipeline
from ui_language import menu_session, mode_name, save_language, tr

TEMPLATE_PATH = Path("bilibili") / "upload_template.json"
CLIP_MODE_PATH = Path(__file__).with_name("clip_mode.json")


def _prompt(text: str, default: str | None = None) -> str:
    if default is None:
        return input(text).strip()
    value = input(text + tr(f" (default: {default}) ", f"（默认 {default}）")).strip()
    return value or default


def _ensure_bili_credential():
    credential = load_credential()
    if not credential:
        print(tr(f"[ERROR] Missing {BILI_LOGIN_INFO}. Please login Bilibili first.",
                 f"[错误] 未找到 {BILI_LOGIN_INFO}，请先登录 B 站。"))
        return None
    ok, err = refresh_credential(credential)
    if not ok:
        print(tr(f"[ERROR] Bilibili login invalid: {err}", f"[错误] B 站登录失效。{err}"))
        return None
    save_credential(credential)
    write_cookie_file(cookie_str_from_credential(credential))
    return credential


def _load_template() -> dict:
    if not TEMPLATE_PATH.exists():
        return {}
    try:
        return json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        print(tr(f"[WARN] Failed to parse {TEMPLATE_PATH}.", f"[警告] 无法解析 {TEMPLATE_PATH}。"))
        return {}


def _choose_replays():
    credential = _ensure_bili_credential()
    if not credential:
        return []
    cookie_str = cookie_str_from_credential(credential)
    init(cookie_str)
    replays = get_replay_list()
    if not replays:
        print(tr("[ERROR] No Bilibili replays found.", "[错误] 没有找到 B 站直播回放。"))
        return []

    print(tr("\n[INFO] Recent Bilibili replays:", "\n[提示] 最近的 B 站直播回放"))
    for idx, r in enumerate(replays, 1):
        start_ts = r.get("start_time", 0)
        start_text = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d %H:%M:%S") if start_ts else tr("unknown", "未知")
        print(tr(f"  [{idx}] live_key={r.get('live_key')} start={start_text}",
                 f"  [{idx}] 回放编号 {r.get('live_key')}  开播时间 {start_text}"))

    raw = _prompt(tr("Select replay numbers (comma-separated)", "请输入回放序号（多个用逗号分隔）"), "1")
    indices = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            indices.append(int(part))
        except ValueError:
            print(tr(f"[WARN] Invalid index: {part}", f"[警告] 序号无效。{part}"))
    indices = [i for i in indices if 1 <= i <= len(replays)]
    if not indices:
        print(tr("[ERROR] No valid replay selected.", "[错误] 没有选择有效回放。"))
        return []
    return [str(replays[i - 1].get("live_key")) for i in indices]


def _get_replay_start_time_by_live_key(live_key: str | None) -> int | None:
    if not live_key:
        return None
    credential = _ensure_bili_credential()
    if not credential:
        return None
    cookie_str = cookie_str_from_credential(credential)
    init(cookie_str)
    replays = get_replay_list()
    for r in replays or []:
        if str(r.get("live_key")) == str(live_key):
            return r.get("start_time")
    return None


def _run_concat(output_dir: Path):
    script = Path("concat_clips.py")
    if not script.exists():
        print(tr("[ERROR] concat_clips.py not found.", "[错误] 未找到 concat_clips.py。"))
        return False
    cmd = [sys.executable, str(script), "--dir", str(output_dir), "--out", "clips_all.mp4", "--strategy", "sync"]
    print(tr(f"[INFO] Merging clips in {output_dir} ...", f"[提示] 正在合并 {output_dir} 中的片段…"))
    try:
        subprocess.run(cmd, check=True, env={**os.environ, "G4P_MENU_LANGUAGE": tr("en", "zh")})
    except subprocess.CalledProcessError as exc:
        print(tr(f"[ERROR] Merge failed: {exc}", f"[错误] 合并失败。{exc}"))
        return False
    return True


def _cleanup_concat_artifacts(output_dir: Path) -> None:
    if not output_dir.exists():
        print(tr(f"[WARN] Cleanup skipped, directory missing: {output_dir}", f"[警告] 目录不存在，已跳过清理。{output_dir}"))
        return
    removed_files = []
    removed_dirs = []

    for path in output_dir.glob("_ffmpeg_concat_list*.txt"):
        if path.is_file():
            try:
                path.unlink()
                removed_files.append(path.name)
            except Exception as exc:
                print(tr(f"[WARN] Failed to remove {path}: {exc}", f"[警告] 无法移除 {path}。{exc}"))

    clips_all = output_dir / "clips_all.mp4"
    if clips_all.exists():
        try:
            clips_all.unlink()
            removed_files.append(clips_all.name)
        except Exception as exc:
            print(tr(f"[WARN] Failed to remove {clips_all}: {exc}", f"[警告] 无法移除 {clips_all}。{exc}"))

    for dir_name in ("_fixed", "_norm"):
        dir_path = output_dir / dir_name
        if dir_path.exists() and dir_path.is_dir():
            try:
                shutil.rmtree(dir_path)
                removed_dirs.append(dir_name)
            except Exception as exc:
                print(tr(f"[WARN] Failed to remove {dir_path}: {exc}", f"[警告] 无法移除 {dir_path}。{exc}"))

    if removed_files or removed_dirs:
        print(tr(f"[INFO] Cleanup done in {output_dir}.", f"[提示] 已清理 {output_dir}。"))
        if removed_files:
            print(tr(f"[INFO] Removed files: {', '.join(removed_files)}", f"[提示] 已移除文件 {', '.join(removed_files)}"))
        if removed_dirs:
            print(tr(f"[INFO] Removed dirs: {', '.join(removed_dirs)}", f"[提示] 已移除目录 {', '.join(removed_dirs)}"))
    else:
        print(tr(f"[INFO] Cleanup skipped, nothing to remove in {output_dir}.", f"[提示] {output_dir} 中没有需要清理的内容。"))


def do_login():
    print(tr("[INFO] Logging into G4P (WeChat QR)...", "[提示] 正在登录和平营地（微信扫码）…"))
    g4p_login()
    print(tr("[INFO] Logging into Bilibili (QR)...", "[提示] 正在登录 B 站（扫码）…"))
    return bili_login.main()


def do_super_settings():
    try:
        from super_dialog import edit_settings
        if edit_settings():
            print(tr("[OK] epic shots settings saved.", "[成功] 已保存「超级精彩击杀」设置。"))
    except (ImportError, RuntimeError) as exc:
        print(tr(f"[ERROR] Cannot open settings. Use the epic shots panel on the export page. {exc}",
                 f"[错误] 无法打开设置。可在导出网页调整「超级精彩击杀」筛选条件。{exc}"))


def _load_clip_mode() -> str | None:
    try:
        data = json.loads(CLIP_MODE_PATH.read_text(encoding="utf-8-sig"))
        mode = data.get("mode") if isinstance(data, dict) else None
        if isinstance(mode, str) and mode in CLIP_MODES:
            return mode
    except FileNotFoundError:
        return "all"
    except (OSError, ValueError) as exc:
        print(tr(f"[WARN] Could not read the clip mode. {exc}", f"[警告] 无法读取剪辑模式。{exc}"))
    # 配置损坏时，避免按错误的模式自动投稿。
    return None


def do_clip_settings(current_mode):
    choices = {"1": "human", "2": "all", "3": "super"}
    while True:
        print(tr("\nChoose a clip mode for options 2, 5, 6, 7, 8 and 10. Your choice is saved automatically.",
                 "\n选择剪辑模式。选项 2、5、6、7、8、10 共用，选择后自动保存。"))
        for number, mode in choices.items():
            active = tr("  (current)", "  （当前）") if mode == current_mode else ""
            print(f"  [{number}] {mode_name(mode)}{active}")
        print(tr("  [4] Edit epic shots filters", "  [4] 设置「超级精彩击杀」筛选条件"))
        print(tr("  [0] Back to the main menu without changing the mode", "  [0] 保持当前模式，返回主菜单"))
        choice = _prompt(tr("Choose 1 / 2 / 3 / 4 / 0 > ", "请选择 1 / 2 / 3 / 4 / 0 > "))
        if choice in ("0", ""):
            return
        if choice == "4":
            do_super_settings()
            continue
        if choice not in choices:
            print(tr("[WARN] Enter 1, 2, 3, 4 or 0.", "[提示] 请输入 1、2、3、4 或 0。"))
            continue
        mode = choices[choice]
        try:
            temp = CLIP_MODE_PATH.with_suffix(".json.tmp")
            temp.write_text(json.dumps({"mode": mode}), encoding="utf-8")
            temp.replace(CLIP_MODE_PATH)
        except OSError as exc:
            print(tr(f"[ERROR] Could not save the clip mode. {exc}", f"[错误] 无法保存剪辑模式。{exc}"))
            return
        print(tr("[OK] Clip mode saved · ", "[成功] 已保存剪辑模式 · ") + mode_name(mode))
        return


def _download_replays(selected, mode):
    try:
        return run_highlight_pipeline(show_progress=True, selected_live_keys=selected, mode=mode)
    except HighlightPipelineError as exc:
        print(tr(f"[ERROR] Replay export failed: {exc}", f"[错误] 回放导出失败。{exc}"))
        return None


def do_download(mode):
    selected = _choose_replays()
    if not selected:
        return 1
    result = _download_replays(selected, mode)
    if not result or not result["success_count"] or result["failed_messages"]:
        return 1
    print(tr("[INFO] Download done.", "[提示] 下载完成。"))
    return 0


def _list_clip_dirs():
    clip_root = Path("clips")
    if not clip_root.exists():
        return []
    return [p for p in clip_root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))]


def do_merge():
    dirs = _list_clip_dirs()
    if not dirs:
        print(tr("[ERROR] No clips directories found.", "[错误] 未找到片段目录。"))
        return 1

    print(tr("\n[INFO] Available clip folders:", "\n[提示] 可用的片段目录"))
    for idx, p in enumerate(dirs, 1):
        print(f"  [{idx}] {p.name}")

    raw = _prompt(tr("Select folders to merge (comma-separated)", "请输入要合并的目录序号（多个用逗号分隔）"), "1")
    indices = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            indices.append(int(part))
        except ValueError:
            print(tr(f"[WARN] Invalid index: {part}", f"[警告] 序号无效。{part}"))
    indices = [i for i in indices if 1 <= i <= len(dirs)]
    if not indices:
        print(tr("[ERROR] No valid folder selected.", "[错误] 未选择有效目录。"))
        return 1

    results = [_run_concat(dirs[idx - 1]) for idx in indices]
    if not all(results):
        print(tr("[ERROR] Some folders could not be merged.", "[错误] 部分目录合并失败。"))
        return 1
    print(tr("[INFO] Merge done.", "[提示] 合并完成。"))
    return 0


def _replay_key_from_folder(name):
    super_match = re.fullmatch(r"(\d+)_super_[0-9a-f]{12}", name)
    if super_match:
        return super_match[1]
    for suffix in (*REPLAY_SUFFIXES.values(), *LEGACY_REPLAY_SUFFIXES.values()):
        if name.endswith(suffix):
            name = name.removesuffix(suffix)
            break
    name = re.sub(r"_timing_\d+-\d+(?:_\d+-\d+)?$", "", name)
    return name if name.isdigit() else None


def _find_merged_candidates(limit: int = 5) -> list[Path]:
    clip_root = Path("clips")
    if not clip_root.exists():
        return []
    candidates = []
    for folder in clip_root.iterdir():
        if not folder.is_dir():
            continue
        if not _replay_key_from_folder(folder.name):
            continue
        merged = folder / "clips_all.mp4"
        if merged.exists():
            candidates.append(merged)
    candidates.sort(key=lambda p: (int(_replay_key_from_folder(p.parent.name)), p.stat().st_mtime), reverse=True)
    return candidates[:limit]


def do_upload():
    template = _load_template()

    candidates = _find_merged_candidates()
    if not candidates:
        print(tr("[ERROR] No clips_all.mp4 found under clips/.", "[错误] 在 clips/ 下未找到 clips_all.mp4。"))
        return 1

    print(tr("\n[INFO] Merged videos:", "\n[提示] 已合并的视频"))
    for idx, p in enumerate(candidates, 1):
        created = datetime.fromtimestamp(p.parent.stat().st_ctime).strftime("%Y-%m-%d %H:%M:%S")
        print(tr(f"  [{idx}] {p} (folder created: {created})", f"  [{idx}] {p}（目录创建时间 {created}）"))

    raw = _prompt(tr("Select a video to upload", "请输入要投稿的视频序号"), "1")
    try:
        index = int(raw)
    except ValueError:
        print(tr("[ERROR] Invalid index.", "[错误] 序号无效。"))
        return 1
    if not (1 <= index <= len(candidates)):
        print(tr("[ERROR] Index out of range.", "[错误] 序号超出范围。"))
        return 1

    video_path = candidates[index - 1]
    replay_start_time = _get_replay_start_time_by_live_key(_replay_key_from_folder(video_path.parent.name))
    return _upload_video_path(video_path, template, replay_start_time=replay_start_time)


def _uploader_type():
    from processing_limits import limit
    cap = limit("upload")
    base = video_uploader.VideoUploader
    if not cap:
        return base

    class LimitedUploader(base):
        async def _preupload(self, page):
            config = await super()._preupload(page)
            # Keep the service-provided ceiling when it is lower than the desktop limit.
            return {**config, "threads": min(cap, config["threads"])}

    return LimitedUploader


def _upload_video_path(video_path: Path, template: dict, replay_start_time: int | None = None,
                       *, local_job=None) -> int:
    tid = template.get("tid", 4)
    tags = template.get("tags", [])
    cover_path = template.get("cover_path", "")

    if not tags:
        print(tr("[ERROR] Template tags missing.", "[错误] 投稿模板缺少标签（tags）。"))
        return 1
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    if not cover_path:
        print(tr("[ERROR] Template cover_path missing.", "[错误] 投稿模板缺少封面路径（cover_path）。"))
        return 1
    if not Path(cover_path).is_file():
        print(tr(f"[ERROR] Cover file not found: {cover_path}", f"[错误] 未找到封面文件 {cover_path}。"))
        return 1

    credential = local_job.credential if local_job is not None else _ensure_bili_credential()
    if not credential:
        print(tr("[ERROR] Bilibili login missing/invalid.", "[错误] 请登录 B 站或刷新登录状态。"))
        return 1

    from output_settings import upload_description, upload_title
    title = upload_title(template.get("title"), replay_start_time)
    desc = upload_description(video_path, template)

    page = video_uploader.VideoUploaderPage(str(video_path), title)
    meta = video_uploader.VideoMeta(
        tid=int(tid),
        title=title,
        desc=desc,
        cover=str(cover_path),
        tags=tags,
        original=bool(template.get("original", True)),
        source=template.get("source") or None,
        no_reprint=bool(template.get("no_reprint", False)),
        recreate=bool(template.get("recreate", False)),
        open_elec=bool(template.get("open_elec", False)),
        up_selection_reply=bool(template.get("up_selection_reply", False)),
        up_close_danmu=bool(template.get("up_close_danmu", False)),
        up_close_reply=bool(template.get("up_close_reply", False)),
        lossless_music=bool(template.get("lossless_music", False)),
        dolby=bool(template.get("dolby", False)),
        watermark=bool(template.get("watermark", False)),
        dynamic=template.get("dynamic") or None,
        delay_time=template.get("delay_time") or None,
    )

    submitted_cid = None
    submit_started = False

    def _log_upload_event(payload):
        nonlocal submitted_cid, submit_started
        if not isinstance(payload, dict):
            return
        name = payload.get("name")
        data = payload.get("data")
        if name == "PRE_SUBMIT":
            submit_started = True
            if local_job is not None:
                local_job.before_submit(data)
            submitted_cid = data[0]["videos"][0]["cid"]
        if name in {"PREUPLOAD", "PRE_COVER", "AFTER_COVER", "PRE_SUBMIT"}:
            print(tr(f"[INFO] {name}", f"[提示] {name}"))
            return
        if name in {"CHUNK_FAILED", "PAGE_SUBMIT_FAILED", "SUBMIT_FAILED", "FAILED"}:
            print(tr(f"[ERROR] {name}: {data}", f"[错误] {name} · {data}"))
            return
        if name == "AFTER_CHUNK" and isinstance(data, (list, tuple)) and data:
            info = data[0] if isinstance(data[0], dict) else None
            if info:
                idx = info.get("chunk_number", 0) + 1
                total = info.get("total_chunk_count", 0)
                print(tr(f"[INFO] Upload chunk {idx}/{total}", f"[提示] 正在上传分块 {idx}/{total}"))

    # 只允许在提交稿件之前换线，防止回执丢失时重复投稿。
    upload_lines = [
        video_uploader.Lines.BDA2,
        video_uploader.Lines.QN,
        video_uploader.Lines.WS,
        video_uploader.Lines.BLDSA,
    ]

    print(tr("[INFO] Uploading...", "[提示] 正在上传…"))
    result = None
    last_exc = None
    for line in upload_lines:
        submitted_cid = None
        submit_started = False
        uploader = _uploader_type()(
            pages=[page],
            meta=meta,
            credential=credential,
            line=line,
        )
        uploader.add_event_listener("__ALL__", _log_upload_event)
        print(tr(f"[INFO] Upload line: {line.name}", f"[提示] 上传线路 {line.name}"))
        try:
            result = sync(uploader.start())
            print(tr(f"[OK] Upload succeeded via line {line.name}.", f"[成功] 已通过线路 {line.name} 上传。"))
            break
        except Exception as exc:
            if submitted_cid is not None or (local_job is not None and local_job.pending.exists()):
                if local_job is not None:
                    print(tr("[WARN] Submission started but no receipt arrived. Select the same recording later to verify. Do not resubmit.",
                             "[警告] 已提交稿件，但还未收到回执。稍后重新选择同一录像进行核实，请勿重复投稿。"))
                else:
                    print(tr("[WARN] Submission started but no receipt arrived. Check Bilibili before resubmitting.",
                             "[警告] 已提交稿件，但还未收到回执。请先到 B 站核对，避免重复投稿。"))
                return 1
            if submit_started:
                print(tr("[WARN] Submission started but no receipt arrived. Check Creator Center before uploading again.",
                         "[警告] 已开始提交稿件，回执未确认。请先在创作中心核对，避免重复投稿。"))
                return 1
            print(tr(f"[WARN] Upload failed on line {line.name}: {exc}", f"[警告] 线路 {line.name} 上传失败。{exc}"))
            last_exc = exc
    if result is None:
        print(tr(f"[ERROR] Upload failed on all lines ({', '.join(l.name for l in upload_lines)}): {last_exc}",
                 f"[错误] 所有线路均上传失败（{', '.join(l.name for l in upload_lines)}）。{last_exc}"))
        return 1

    if local_job is not None:
        local_job.save(result)
    if isinstance(result, dict):
        bvid = result.get("bvid")
        aid = result.get("aid")
        print(tr(f"[OK] Upload completed. bvid={bvid} aid={aid}", f"[成功] 投稿完成。bvid={bvid} aid={aid}"))
        add_replay(template, credential, title, result, submitted_cid)
        alert.send_alert(
            "upload_complete",
            "Bilibili upload completed",
            f"bvid={bvid} aid={aid} file={video_path}",
        )
    else:
        print(tr(f"[OK] Upload completed. result={result}", f"[成功] 投稿完成。返回结果 {result}"))
        alert.send_alert(
            "upload_complete",
            "Bilibili upload completed",
            f"result={result} file={video_path}",
        )
    return 0


def _get_latest_replay_key():
    credential = _ensure_bili_credential()
    if not credential:
        return None
    cookie_str = cookie_str_from_credential(credential)
    init(cookie_str)
    replays = get_replay_list()
    if not replays:
        return None
    return str(replays[0].get("live_key"))


def _get_recent_replay_keys(limit: int) -> list[str]:
    credential = _ensure_bili_credential()
    if not credential:
        return []
    cookie_str = cookie_str_from_credential(credential)
    init(cookie_str)
    replays = get_replay_list()
    if not replays:
        return []
    # B 站从最新一场开始返回，先取最近 N 场，再从旧到新剪辑、投稿。
    return [str(r["live_key"]) for r in reversed(replays[:limit]) if r.get("live_key")]


def _prompt_recent_replay_count(default: int = 1) -> int:
    raw = _prompt(tr("How many recent replays to process", "要处理最近几场回放"), str(default))
    try:
        count = int(raw)
    except ValueError:
        print(tr(f"[WARN] Invalid replay count: {raw}. Fallback to {default}.",
                 f"[提示] 回放场数 {raw} 无效，将使用默认值 {default}。"))
        return default
    if count <= 0:
        print(tr(f"[WARN] Replay count must be > 0. Fallback to {default}.", f"[提示] 回放场数必须大于 0，将使用默认值 {default}。"))
        return default
    return count


def _run_all_in_one_for_replays(selected_keys: list[str], mode: str) -> int:
    if not selected_keys:
        print(tr("[ERROR] No Bilibili replay found.", "[错误] 没有找到 B 站直播回放。"))
        return 1
    print(tr(f"[INFO] Processing recent replays: {', '.join(selected_keys)}",
             f"[提示] 正在处理最近的回放 {', '.join(selected_keys)}"))

    result = _download_replays(selected_keys, mode)
    if not result or not result.get("replay_results"):
        return 1

    template = _load_template()
    completed_outputs = []
    failed_live_keys = []

    for replay_result in result["replay_results"]:
        live_key = replay_result.get("live_key")
        if replay_result.get("skipped_reason"):
            continue
        if replay_result.get("failed_messages") or not replay_result.get("clip_files"):
            print(tr(f"[WARN] Replay {live_key} is incomplete. Skipping merge and upload.",
                     f"[警告] 回放 {live_key} 不完整，已跳过合并和投稿。"))
            failed_live_keys.append(str(live_key))
            continue
        output_dir = Path(replay_result["output_dir"])
        if not output_dir.is_dir():
            print(tr(f"[ERROR] Output directory missing for live_key={live_key}.", f"[错误] 找不到回放 {live_key} 的输出目录。"))
            failed_live_keys.append(str(live_key))
            continue

        if not _run_concat(output_dir):
            failed_live_keys.append(str(live_key))
            continue

        merged_path = output_dir / "clips_all.mp4"
        if not merged_path.exists():
            print(tr(f"[ERROR] Merged video missing for live_key={live_key}.", f"[错误] 找不到回放 {live_key} 的合并视频。"))
            failed_live_keys.append(str(live_key))
            continue

        replay_start_time = _get_replay_start_time_by_live_key(str(live_key))
        upload_result = _upload_video_path(merged_path, template, replay_start_time=replay_start_time)
        if upload_result != 0:
            failed_live_keys.append(str(live_key))
            continue

        completed_outputs.append(str(merged_path))
        _cleanup_concat_artifacts(output_dir)

    if failed_live_keys:
        print(tr(f"[ERROR] All-in-one failed for live_key: {', '.join(failed_live_keys)}",
                 f"[错误] 以下回放处理失败。{', '.join(failed_live_keys)}"))
        return 1
    if not completed_outputs:
        print(tr("[INFO] No eligible clips. Skipping merge and upload.", "[提示] 没有符合条件的片段，已跳过合并和投稿。"))
        return 1

    alert.send_alert(
        "all_in_one_complete",
        "All-in-one completed",
        f"merged={', '.join(completed_outputs)}",
    )
    return 0


def do_all_in_one(mode):
    print(tr("[INFO] Logging into G4P (WeChat QR)...", "[提示] 正在登录和平营地（微信扫码）…"))
    # g4p_login()
    print(tr("[INFO] Logging into Bilibili (QR)...", "[提示] 正在登录 B 站（扫码）…"))
    if bili_login.main() != 0:
        return 1

    latest_key = _get_latest_replay_key()
    if not latest_key:
        print(tr("[ERROR] No Bilibili replay found.", "[错误] 没有找到 B 站直播回放。"))
        return 1
    return _run_all_in_one_for_replays([latest_key], mode)


def do_all_in_one_recent(mode):
    print(tr("[INFO] Logging into G4P (WeChat QR)...", "[提示] 正在登录和平营地（微信扫码）…"))
    # g4p_login()
    print(tr("[INFO] Logging into Bilibili (QR)...", "[提示] 正在登录 B 站（扫码）…"))
    if bili_login.main() != 0:
        return 1

    replay_count = _prompt_recent_replay_count(1)
    selected_keys = _get_recent_replay_keys(replay_count)
    return _run_all_in_one_for_replays(selected_keys, mode)


def do_cleanup():
    dirs = _list_clip_dirs()
    if not dirs:
        print(tr("[ERROR] No clips directories found.", "[错误] 未找到片段目录。"))
        return 1

    print(tr("\n[INFO] Available clip folders:", "\n[提示] 可用的片段目录"))
    for idx, p in enumerate(dirs, 1):
        print(f"  [{idx}] {p.name}")

    raw = _prompt(tr("Select folders to clean up (comma-separated)", "请输入要清理的目录序号（多个用逗号分隔）"), "1")
    indices = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            indices.append(int(part))
        except ValueError:
            print(tr(f"[WARN] Invalid index: {part}", f"[警告] 序号无效。{part}"))
    indices = [i for i in indices if 1 <= i <= len(dirs)]
    if not indices:
        print(tr("[ERROR] No valid folder selected.", "[错误] 未选择有效目录。"))
        return 1

    for idx in indices:
        _cleanup_concat_artifacts(dirs[idx - 1])
    print(tr("[INFO] Cleanup done.", "[提示] 清理完成。"))
    return 0


def do_local_video(mode):
    try:
        from local_video import choose_video, run
        print(tr("[INFO] Select a local recording in the file dialog.", "[提示] 请在文件选择窗口中选择本地录像。"), flush=True)
        source = choose_video()
        if not source:
            print(tr("[INFO] Selection canceled.", "[提示] 已取消选择。"))
            return 0
        print(tr("\nChoose how to match the recording to Camp data", "\n选择本地录像与营地战绩的匹配方式"))
        print(tr("  [1] Automatic matching (default, press Enter)", "  [1] 自动匹配（默认，直接回车）"))
        print(tr("  [2] Manual calibration (select a match, then enter the first elimination time and kill count)",
                 "  [2] 手动校准（选择对局，输入录像中首次淘汰的秒数和对应的局内第几杀）"))
        print(tr("  [0] Back to the main menu", "  [0] 返回主菜单"))
        while True:
            choice = _prompt(tr("Choose 1 / 2 / 0 > ", "请选择 1 / 2 / 0 > "))
            if choice == "0":
                return 0
            if choice in ("", "1"):
                return run(source, _load_template(), _upload_video_path, mode=mode)
            if choice == "2":
                return run(source, _load_template(), _upload_video_path, mode=mode, manual=True)
            print(tr("[WARN] Enter 1, 2 or 0.", "[提示] 请输入 1、2 或 0。"))
    except KeyboardInterrupt:
        print(tr("[INFO] Local video processing stopped.", "[提示] 已停止处理本地录像。"))
    except Exception as exc:
        print(tr(f"[ERROR] Local video processing failed: {exc}", f"[错误] 本地录像处理失败。{getattr(exc, 'zh', exc)}"))
    return 1


def _schedule_shutdown(delay_seconds: int = 180) -> None:
    minutes = max(1, int(round(delay_seconds / 60)))
    print(tr(f"[INFO] Task completed. Scheduling shutdown in {minutes} minute(s).", f"[提示] 任务完成，计划在 {minutes} 分钟后关机。"))
    print(tr("[INFO] To cancel: run 'shutdown /a' in a new terminal.", "[提示] 如需取消关机，请在新终端运行 shutdown /a。"))
    try:
        subprocess.run(["shutdown", "/s", "/t", str(int(delay_seconds))], check=False)
    except Exception as exc:
        print(tr(f"[ERROR] Failed to schedule shutdown: {exc}", f"[错误] 无法安排关机。{exc}"))


@menu_session()
def main():
    while True:
        mode = _load_clip_mode()
        current = mode_name(mode) if mode else tr("Invalid mode. Select 11 to change it.", "配置无效，请按 11 重新设置。")
        print(tr("\nCurrent clip mode · ", "\n当前剪辑模式 · ") + current)
        print(tr("Select action:", "请选择操作"))
        print(tr("  [1] Login (G4P + Bilibili)", "  [1] 登录和平营地和 B 站"))
        print(tr("  [2] Download Bilibili replay clips", "  [2] 下载 B 站直播回放片段"))
        print(tr("  [3] Merge clips", "  [3] 合并片段"))
        print(tr("  [4] Upload to Bilibili", "  [4] 投稿到 B 站"))
        print(tr("  [5] Latest replay (download, merge and upload)", "  [5] 最新一场回放（下载、合并并投稿）"))
        print(tr("  [6] Latest replay (same as 5, shut down after 3 minutes)",
                 "  [6] 最新一场回放（同 5，成功后 3 分钟关机）"))
        print(tr("  [7] Last N replays, oldest first (download, merge and upload)",
                 "  [7] 最近 N 场回放（从旧到新下载、合并并投稿）"))
        print(tr("  [8] Last N replays (same as 7, shut down after 3 minutes)",
                 "  [8] 最近 N 场回放（同 7，成功后 3 分钟关机）"))
        print(tr("  [9] Cleanup merged artifacts", "  [9] 清理合并产物"))
        print(tr("  [10] Local video (auto-edit and upload to Bilibili)", "  [10] 本地录像（自动剪辑并投稿到 B 站）"))
        print(tr("  [11] Clip mode and epic shots settings", "  [11] 剪辑模式与「超级精彩击杀」设置"))
        print(tr("  [12] Switch to Simplified Chinese", "  [12] 切换到英文（English）"))
        print(tr("  [0] Exit", "  [0] 退出"))
        choice = _prompt(tr("Your choice", "请输入选项"), "0")
        if mode is None and choice in ("2", "5", "6", "7", "8", "10"):
            print(tr("[WARN] Invalid clip mode. Select option 11 to choose a mode.", "[提示] 请先按 11 设置有效的剪辑模式。"))
            continue
        if choice == "1":
            do_login()
        elif choice == "2":
            do_download(mode)
        elif choice == "3":
            do_merge()
        elif choice == "4":
            do_upload()
        elif choice == "5":
            do_all_in_one(mode)
        elif choice == "6":
            result = do_all_in_one(mode)
            if result == 0:
                _schedule_shutdown(180)
                return 0
            print(tr("[WARN] Task failed. Shutdown skipped.", "[警告] 任务失败，已跳过关机。"))
        elif choice == "7":
            do_all_in_one_recent(mode)
        elif choice == "8":
            result = do_all_in_one_recent(mode)
            if result == 0:
                _schedule_shutdown(180)
                return 0
            print(tr("[WARN] Task failed. Shutdown skipped.", "[警告] 任务失败，已跳过关机。"))
        elif choice == "9":
            do_cleanup()
        elif choice == "10":
            do_local_video(mode)
        elif choice == "11":
            do_clip_settings(mode)
        elif choice == "12":
            try:
                save_language(tr("zh", "en"))
            except OSError as exc:
                print(tr("[WARN] Language changed for this session only.", "[提示] 本次语言切换仅在当前会话生效。"), exc)
        elif choice == "0":
            return 0
        else:
            print(tr("[WARN] Invalid choice.", "[提示] 选项无效。"))


if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    raise SystemExit(main())
