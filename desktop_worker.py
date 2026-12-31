"""One desktop action per process. UTF-8 JSON travels through anonymous pipes only."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

from ui_language import menu_session, tr
from processing_limits import limit, processing_limits, run_stage
from output_settings import clip_timing, download_workers, read_preferences, save_preferences, upload_template

ROOT = Path(__file__).resolve().parent
BIN = ROOT / "bin"
CLIPS = ROOT / "clips"
MODE_PATH = ROOT / "clip_mode.json"
MODES = ("human", "all", "super")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


_send_lock = threading.Lock()


def send(event, **data):
    with _send_lock:
        print(json.dumps(dict(event=event, **data), ensure_ascii=False), file=sys.__stdout__, flush=True)


def safe_text(text):
    text = re.sub(r"https?://[^\s]+", "[URL]", str(text), flags=re.I)
    if re.search(r"(?i)cookies?[\"']?\s*[:=]|sessdata|access.?token|qrsig|bili_jct|"
                 r"openid|qrcode|[\"']?token[\"']?\s*[:=]|refresh.?token|authorization[\"']?\s*[:=]|"
                 r"ac_time_value|_wx_code|buvid[34]|dedeuserid|bili_ticket", text):
        return tr("Private sign-in details hidden.", "已隐藏登录信息。")
    return text.strip()[:600]


class TaskLog(io.TextIOBase):
    def __init__(self):
        self._lines = threading.local()

    @property
    def encoding(self):
        return "utf-8"

    def write(self, data):
        lines = (getattr(self._lines, "partial", "") + data.replace("\r", "\n")).split("\n")
        self._lines.partial = lines.pop()[-1500:]
        for line in lines:
            if line.strip() and not line.startswith(("[Cmd]", "====", "----")):
                send("log", text=safe_text(line))
        return len(data)


def mode_value():
    try:
        value = json.loads(MODE_PATH.read_text(encoding="utf-8-sig")).get("mode")
        return value if value in MODES else None
    except FileNotFoundError:
        return "all"
    except (OSError, ValueError, AttributeError):
        return None


def save_mode(mode):
    if mode not in MODES:
        raise ValueError(tr("Select a clip mode.", "请选择剪辑模式。"))
    temp = MODE_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps({"mode": mode}), encoding="utf-8")
    temp.replace(MODE_PATH)


def has_bili():
    try:
        info = json.loads(Path("BiliLoginInfo.json").read_text(encoding="utf-8-sig"))
        return bool(info.get("sessdata") or (info.get("cookies") or {}).get("SESSDATA"))
    except (OSError, ValueError, AttributeError):
        return False


def folder_info(folder):
    from concat_clips import collect_clips, sort_key
    folder = Path(folder).resolve(strict=True)
    files, _ = collect_clips(folder)
    movies = [f for f in folder.glob("clips_all*.mp4")
              if re.fullmatch(r"clips_all(?:_\d+)?\.mp4", f.name) and f.is_file()]
    movie = max(movies, key=lambda f: f.stat().st_mtime_ns, default=None)
    if not files and not movie:
        raise ValueError(tr("No clip_<time>_<duration>.mp4 clips found in this folder.",
                            "该目录没有可合并的 clip_时间_时长.mp4 片段。"))
    stamp = sort_key(files[0])[0] if files else movie.stat().st_mtime
    if not 946684800 <= stamp <= 4102444800:
        stamp = folder.stat().st_mtime
    return dict(path=str(folder), name=folder.name, date=datetime.fromtimestamp(stamp).strftime("%Y-%m-%d  %H:%M"),
                count=len(files), size=sum(f.stat().st_size for f in files),
                sample=str(files[0] if files else movie), movie=str(movie or ""),
                local=any((folder / name).is_file() for name in ("local_plan.json", "camp_events.json")))


def folders(prefs=None):
    prefs = prefs or read_preferences()
    items = []
    replay = Path(prefs["replay_root"] or CLIPS)
    roots = [replay, CLIPS]
    if prefs["local_root"]:
        roots.append(Path(prefs["local_root"]))
    for root in dict.fromkeys(roots):
        try:
            children = list(root.iterdir())
        except OSError:
            # 自定义目录可能位于已断开的移动硬盘，仍要允许打开设置页。
            continue
        for folder in children:
            try:
                if not folder.is_dir() or folder.name.startswith((".", "_")) or folder.is_symlink():
                    continue
                if root not in (replay, CLIPS) and not (folder / "local_plan.json").is_file():
                    continue
                items.append(folder_info(folder))
            except (OSError, ValueError, OverflowError):
                continue
    return sorted(items, key=lambda item: item["date"], reverse=True)


def current_accounts(request):
    from desktop_accounts import selected_paths
    paths = selected_paths()
    if not paths:
        raise ValueError(tr("Select a Camp account in Accounts.", "请先到账号管理选中营地账号。"))
    if sorted(request["accounts"]) != sorted(p.as_posix() for p in paths):
        raise ValueError(tr("Your accounts changed. Refresh and try again.", "账号选择已变化，请刷新后重试。"))
    return paths


def cancellation_event():
    """The desktop closes its write pipe to request a clean stop."""
    cancel = threading.Event()

    def wait_cancel():
        try:
            os.read(sys.stdin.fileno(), 1)
        finally:
            cancel.set()

    if os.environ.get("G4P_DESKTOP_PIPE") == "1":
        threading.Thread(target=wait_cancel, daemon=True).start()
    return cancel


def login(request):
    from desktop_accounts import add_account, save_selection, selected_paths, LoginCancelled
    cancel = cancellation_event()

    def qr(raw):
        if not cancel.is_set():
            send("qr", image=base64.b64encode(raw).decode("ascii"))

    def status(code):
        send("status", status=code)

    if request["method"] == "bili":
        from bilibili import bili_login
        from bilibili.bili_auth import save_credential, write_cookie_file, cookie_str_from_credential
        try:
            cred = bili_login._qr_login(True, on_qr=qr, on_status=status, cancel=cancel)
            if not (cred.sessdata and cred.bili_jct and bili_login.sync(cred.check_valid())):
                raise ValueError()
        except InterruptedError:
            raise
        except Exception:
            raise ValueError(tr("Bilibili sign-in failed or expired. Request another QR code.",
                                "B 站登录未成功或二维码已过期，请重新获取。")) from None
        if cancel.is_set():
            raise InterruptedError()
        save_credential(cred)
        write_cookie_file(cookie_str_from_credential(cred))
        return {}
    previous = [p.as_posix() for p in selected_paths()]
    try:
        row = add_account(request["name"], request["method"], qr, cancel, status,
                          replace_key=request.get("replace"))
    except LoginCancelled:
        raise InterruptedError() from None
    # Adding another account should not silently change which roles are being searched.
    if not request.get("replace"):
        save_selection(previous or [row["key"]])
    return row


def manual_prompt(duration, candidates):
    rows = []
    for role, battle in candidates:
        rows.append(dict(date=datetime.fromtimestamp(int(battle["startime"])).strftime("%Y-%m-%d  %H:%M:%S"),
                         role=str(role["roleName"]), mode=battle.get("modeDesc") or "",
                         map=battle.get("mapDesc") or "", kills=int(battle.get("killingCount") or 0)))
    send("calibration", duration=duration, matches=rows)
    response = json.loads(sys.stdin.readline() or "null")
    if response is None:
        raise InterruptedError()
    return response["index"], float(response["seconds"]), response["number"]


def new_movie(folder):
    path = folder / "clips_all.mp4"
    i = 1
    while path.exists():
        i += 1
        path = folder / f"clips_all_{i}.mp4"
    return path


def merge_progress(stage, current, total):
    if stage == "verify":
        send("progress", text=tr("Checking frame count and track timing…", "正在核对成片帧数和音画时长…"))
        return
    title = {"probe": tr("Checking clips", "检查片段"), "cuts": tr("Preparing cuts", "处理切点"),
             "mux": tr("Merging video and audio", "合并音画")}[stage]
    detail = f"{current / total:.0%}" if stage == "mux" else f"{current}/{total}"
    send("progress", text=f"{title}  {detail}", current=current, total=total)


def merge_folder(folder, strategy, cancel, *, lanes=1):
    from concat_clips import collect_clips
    folder = Path(folder).resolve(strict=True)
    files, _ = collect_clips(folder)
    if not files:
        raise ValueError(tr("No clips selected.", "没有可合并的片段。"))
    target = new_movie(folder)
    print(tr(f"Joining {len(files)} clips in {folder.name}", f"正在合并 {folder.name} 的 {len(files)} 个片段"))
    if strategy == "sync":
        from sync_merge import merge_synced
        from clip_catalog import catalog
        timing = {}
        try:
            merge_synced(files, target, ffmpeg=BIN / "ffmpeg.exe", ffprobe=BIN / "ffprobe.exe",
                         cancel_event=cancel, progress=merge_progress if lanes == 1 else None, timing=timing)
        except ValueError as exc:
            raise ValueError(tr("Sync merge stopped. Check the clips or select Full re-encode. ",
                                "同步拼接已停止。请检查片段，或手动选择「完整重编码」。") + str(exc)) from exc
        if (folder / "clip_index.json").is_file():
            catalog(folder, movie=target, timing=timing, write=True, files=files)
    elif strategy == "reencode":
        cmd = [sys.executable, "-X", "utf8", "-u", str(ROOT / "concat_clips.py"),
               "--dir", str(folder), "--out", target.name, "--strategy", "reencode",
               "--workers", str(max(1, limit("encode") // lanes))]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              creationflags=NO_WINDOW, encoding="utf-8", errors="replace") as process:
            for line in process.stdout:
                print(line, end="")
            if process.wait():
                raise ValueError(tr("Full re-encode failed. See the task log.", "完整重编码失败，请查看任务日志。"))
    else:
        raise ValueError(tr("Choose a merge method.", "请选择合并方式。"))
    if not target.is_file() or not target.stat().st_size:
        raise ValueError(tr("The merged video is missing.", "未生成成片。"))
    return target


def merge_batch(paths, strategy, cancel):
    folders = [Path(p).resolve() for p in paths]
    if len(set(folders)) != len(folders):
        raise ValueError(tr("Duplicate merge folder.", "同一目录不能重复合并。"))
    lanes = min(limit("merge"), len(folders))
    if strategy == "reencode":
        lanes = min(lanes, limit("encode"))

    def merge(path):
        if lanes == 1:
            return merge_folder(path, strategy, cancel)
        return merge_folder(path, strategy, cancel, lanes=lanes)

    def progress(done, total):
        send("progress", text=tr(f"Merged folders  {done}/{total}", f"已合并目录  {done}/{total}"),
             current=done, total=total)

    if folders:
        progress(0, len(folders))
    movies = run_stage("merge", merge, folders, workers=lanes, cancel=cancel, progress=progress)
    for movie in movies:
        send("output", path=str(movie))
    return movies


def replay(request):
    import all_in_one as menu
    from main import run_highlight_pipeline
    cancel = cancellation_event()
    accounts = current_accounts(request)
    upload = request.get("upload") is True
    if upload and not request.get("merge"):
        raise ValueError(tr("Merge the clips before uploading.", "投稿前请先合并片段。"))
    if not (request.get("keys") or request.get("count")):
        raise ValueError(tr("Select a replay first.", "请选择回放。"))

    prefs = read_preferences()
    workers = download_workers(prefs)

    def progress(key, index, total):
        if cancel.is_set():
            raise InterruptedError()
        send("progress", text=tr(f"Clips  {index}/{total}  ·  up to {workers} parallel downloads",
                                 f"已处理片段  {index}/{total}  ·  最多 {workers} 个并行下载"),
             current=index, total=total)

    template = upload_template() if upload else {}
    result = run_highlight_pipeline(False, request.get("keys"), request["mode"],
                                    account_paths=accounts, recent_count=request.get("count"), progress=progress,
                                    output_root=prefs["replay_root"], timing=clip_timing(prefs),
                                    download_workers=workers, cancel=cancel)
    failures = []
    completed = 0
    rows = result["replay_results"]
    ready = []
    for row in rows:
        if row.get("skipped_reason"):
            continue
        if row.get("failed_messages") or not row.get("clip_files"):
            failures.append(row["live_key"])
        else:
            ready.append(row)
    paths = [Path(row["output_dir"]) for row in ready]
    movies = merge_batch(paths, request.get("strategy", "sync"), cancel) if request.get("merge") else paths
    for row, movie in zip(ready, movies):
        if cancel.is_set():
            raise InterruptedError()
        if not request.get("merge"):
            send("output", path=str(movie))
        if upload and menu._upload_video_path(movie, template, row["start_time"]) != 0:
            failures.append(row["live_key"])
            continue
        completed += 1
    if failures:
        raise ValueError(tr(f"Failed replays: {', '.join(failures)}", f"以下场次未完整处理。{', '.join(failures)}"))
    if not completed:
        raise ValueError(tr("No highlights found. Nothing uploaded.", "没有匹配的精彩片段，未投稿。"))
    return dict(completed=completed, clips=result["success_count"])


def dispatch(req):
    if req["op"] in ("replay", "local", "merge", "upload", "backfill", "clips"):
        with processing_limits(read_preferences()):
            return _dispatch(req)
    return _dispatch(req)


def _dispatch(req):
    op = req["op"]
    if op == "upload_form":
        from output_settings import upload_form
        return upload_form(req.get("path", ""))
    if op == "state":
        from desktop_accounts import list_accounts
        prefs = read_preferences()
        from output_settings import upload_form
        try:
            form = upload_form(prefs["template_path"], prefs["upload"])
        except (ValueError, OSError, TypeError, AttributeError, OverflowError):
            form = {}
        return dict(upload_form=form, mode=mode_value(), accounts=list_accounts(), bili=has_bili(), folders=folders(prefs), preferences=prefs,
                    media=all((BIN / exe).is_file() for exe in ("ffmpeg.exe", "ffprobe.exe")))
    if op == "preferences":
        prefs = save_preferences(req["preferences"])
        if req.get("language"):
            from ui_language import save_language
            save_language(req["language"])
        return prefs
    if op in ("clips", "backfill"):
        from clip_catalog import backfill, catalog
        folder = Path(req["path"]).resolve(strict=True)
        if op == "backfill":
            cancel = cancellation_event()

            def progress(i, count):
                if cancel.is_set():
                    raise InterruptedError()
                send("progress", text=tr(f"Checking matches  {i}/{count}", f"核对营地对局  {i}/{count}"),
                     current=i, total=count)

            backfill(folder, current_accounts(req), progress)
        return catalog(folder, write=op == "backfill")
    if op == "folder":
        return folder_info(req["path"])
    if op == "select":
        from desktop_accounts import save_selection
        save_selection(req["keys"])
    elif op == "delete_account":
        from desktop_accounts import delete_account
        delete_account(req["key"])
    elif op == "check":
        from desktop_accounts import check_account
        return check_account(req["key"])
    elif op == "login":
        return login(req)
    elif op == "mode":
        save_mode(req["mode"])
    elif op == "language":
        from ui_language import save_language
        save_language(req["language"])
    elif op == "settings":
        from super_dialog import edit_settings
        return dict(saved=edit_settings())
    elif op == "replays":
        from main import _fetch_bili_replays, _ensure_cookie, replay_pages
        from all_in_one import _replay_key_from_folder
        cancel = cancellation_event()
        data = replay_pages(_fetch_bili_replays(_ensure_cookie()), cancel=cancel)
        prefs = read_preferences()
        root = Path(prefs["replay_root"] or CLIPS).resolve()
        clips, movies = set(), set()
        for folder in folders(prefs):
            if folder["local"] or Path(folder["path"]).parent != root:
                continue
            key = _replay_key_from_folder(folder["name"])
            if folder["count"]:
                clips.add(key)
            if folder["movie"]:
                movies.add(key)
        return dict(replays=[dict(key=str(r["live_key"]), start=int(r["start_time"]), end=int(r["end_time"]),
                                  has_clips=str(r["live_key"]) in clips, has_movie=str(r["live_key"]) in movies)
                             for r in sorted(data, key=lambda item: int(item["start_time"]), reverse=True)])
    elif op == "replay":
        return replay(req)
    elif op == "local":
        import all_in_one as menu
        from local_video import run
        upload = menu._upload_video_path if req.get("upload") is True else None
        prefs = read_preferences()
        result = run(req["path"], upload_template() if upload else {}, upload, mode=req["mode"], manual=req["manual"],
                     output_root=prefs["local_root"], timing=clip_timing(prefs),
                     account_paths=current_accounts(req), manual_prompt=manual_prompt,
                     on_output=lambda p: send("output", path=str(p)))
        if result:
            raise ValueError(tr("Local upload failed. The edit is saved.", "本地录像投稿失败，成片已保留。"))
    elif op == "merge":
        paths = list(dict.fromkeys(req["paths"]))
        cancel = cancellation_event()
        if not paths:
            raise ValueError(tr("Choose a folder.", "请选择片段目录。"))
        merge_batch(paths, req["strategy"], cancel)
    elif op in ("upload_preview", "upload"):
        import all_in_one as menu
        from clip_catalog import movie_metadata
        from output_settings import upload_description, upload_title
        path = Path(req["path"]).resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".mp4":
            raise ValueError(tr("Select an MP4 file.", "请选择 MP4 文件。"))
        if (path.parent / "local_plan.json").exists():
            raise ValueError(tr("Use Local recording to resume this submission and check its receipt.",
                                "请从「本地录像」选择原片续传，以便核对投稿回执。"))
        template = upload_template()
        start = req.get("start") or movie_metadata(path).get("start")
        if not start:
            key = menu._replay_key_from_folder(path.parent.name)
            start = (menu._get_replay_start_time_by_live_key(key) if key else None) or int(path.stat().st_mtime)
        tags = template.get("tags", [])
        delay = template.get("delay_time")
        preview = dict(title=upload_title(template.get("title"), start),
                       description=upload_description(path, template), start=start,
                       tid=template.get("tid", 4), tags=", ".join(tags) if isinstance(tags, list) else str(tags),
                       cover=template.get("cover_path", ""), original=bool(template.get("original", True)),
                       schedule=datetime.fromtimestamp(delay).strftime("%Y-%m-%d %H:%M") if isinstance(delay, int) and delay else "")
        if op == "upload_preview":
            return preview
        if "preview" in req and preview != req["preview"]:
            raise ValueError(tr("Upload details have changed. Review again.", "投稿内容已变化，请重新确认。"))
        if menu._upload_video_path(path, template, start):
            raise ValueError(tr("Upload failed. Check the task log.", "投稿失败，请查看任务日志。"))
    else:
        raise ValueError("Unknown desktop action.")
    return {}


def main():
    os.chdir(ROOT)
    req = {}
    try:
        req = json.loads(sys.stdin.readline())
        with menu_session(), contextlib.redirect_stdout(TaskLog()), contextlib.redirect_stderr(TaskLog()):
            data = dispatch(req)
        send("result", data=data)
        return 0
    except (InterruptedError, KeyboardInterrupt):
        send("cancelled")
    except Exception as exc:
        with menu_session():
            if req.get("op") in ("login", "check") and not isinstance(exc, ValueError):
                msg = tr("Could not complete sign-in. Please retry.", "登录未完成，请重试。")
            elif isinstance(exc, ModuleNotFoundError):
                msg = tr(f"Missing Python dependency: {exc.name}", f"项目环境缺少 Python 依赖 {exc.name}。")
            else:
                msg = safe_text(tr(str(exc), getattr(exc, "zh", str(exc))))
            send("error", text=msg or tr("Task failed.", "任务失败。"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
