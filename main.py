import asyncio
from contextlib import contextmanager
from copy import copy
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Sequence

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, FileResponse

from auto_cut import get_wonderful_times, preprocess_wonderful
from clip_labels import AFTER, BEFORE, CLIP_MODES, REPLAY_SUFFIXES, camp_label, clip_filename, write_timeline
from bilibili.bili_auth import ensure_cookie, BiliAuthError
from bili_replay_min import init, get_replay_list, get_streams, cut_hls_segment, concat_mp4_segments
from g4p_battles import g4p_login, is_g4p_logged_in, qq_qr_login_flow
from g4p_accounts import list_account_paths, make_account_path
from game_for_peace.account import LOGIN_INFO_PATH, get_account_manager
from game_for_peace.gp_client import GpRequestClient
from super_highlights import select_events
from super_settings import DEFAULTS, FIELDS, GROUPS, load_settings, save_settings, super_suffix, validate_settings
from processing_limits import run_stage, limit
from ui_language import mode_name, tr
from weapon_catalog import WEAPON_GROUPS, WEAPON_LABELS
from tqdm import tqdm

COOKIE_FILE = Path("cookie.txt")
CLIP_ROOT = Path("clips")
RECORDING_TAB_MODES = [('计分', ['全部']), ('不计分', ['全部'])]
QUERY_RANGE_SECONDS = 186400
REPLAY_BATTLE_LOOKBACK_SECONDS = 20 * 60
REQUEST_RETRIES = 20
REQUEST_RETRY_DELAY_SECONDS = 2
REPLAY_STATUS_RETRIES = 15


class HighlightPipelineError(RuntimeError):
    """Raised when the highlight pipeline fails."""


def _ensure_cookie() -> str:
    try:
        return ensure_cookie()
    except BiliAuthError as exc:
        if os.environ.get("G4P_DESKTOP_PIPE") == "1":
            raise HighlightPipelineError(tr("Sign in to Bilibili in Accounts and try again.",
                                            "请先到「账号管理」扫码登录 B 站，再重试。")) from exc
        if not COOKIE_FILE.exists():
            COOKIE_FILE.write_text("PUT_YOUR_BILIBILI_COOKIE_HERE", encoding="utf-8")
        raise HighlightPipelineError(str(exc))


def _progress(iterable: Sequence, enabled: bool, **kwargs):
    if enabled:
        return tqdm(iterable, ascii=True, **kwargs)
    return iterable


def _call_with_retry(action: str, func, attempts: int = REQUEST_RETRIES, delay_seconds: int = REQUEST_RETRY_DELAY_SECONDS):
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                break
            print(tr(f"[WARN] {action} failed on attempt {attempt}/{attempts}. Retrying in {delay_seconds}s. {exc}",
                     f"[WARN] {action}失败（第 {attempt}/{attempts} 次），{delay_seconds} 秒后重试。{exc}"))
            time.sleep(delay_seconds)
    raise last_exc


def _collect_battles_in_windows(
    g4p_client,
    windows: Sequence[tuple[float, float]],
    roleId: str,
    *,
    page_count: int | None = None,
    page_size: int = 30,
    include_team: bool = False,
    include_classic: bool = True,
):
    """营地按开局时间倒序分页。各分类分别翻到最早需要的时刻，只保留指定时段。"""
    if not windows:
        return []
    earliest = min(start for start, _ in windows)
    tabs = _call_with_retry(tr("Get match filters", "获取战绩筛选条件"), g4p_client.get_battle_mode_tabs)
    matches = {}
    categories = list(RECORDING_TAB_MODES) if include_classic else []
    if include_team:
        categories.append(("团竞", ["全部"]))
    for t in categories:
        tab = next((x for x in tabs if x["tabName"] == t[0]), None)
        if not tab:
            continue
        modes = [x['mode'] for x in tab['modeList'] if x['name'] in t[1]]
        if not modes:
            continue
        seen = set()
        page = 1
        while page_count is None or page <= page_count:
            battles = _call_with_retry(
                tr(f"Get matches for role {roleId}, page {page}", f"获取角色 {roleId} 的第 {page} 页战绩"),
                lambda: g4p_client.get_pubg_battle_list(
                    page=page,
                    count=page_size,
                    tabIndex=tab['tabIndex'],
                    modes=modes,
                    role_id=roleId,
                ),
            )
            batch = battles.get('list') or []
            if not batch:
                break
            previous_count = len(seen)
            oldest = None
            for battle in batch:
                key = str(battle["battleId"])
                seen.add(key)
                stamp = int(battle["startime"])
                if oldest is None or stamp < oldest:
                    oldest = stamp
                if any(start <= stamp <= end for start, end in windows):
                    matches[key] = dict(battle, _team=True) if t[0] == "团竞" else battle
            if len(seen) == previous_count:
                print(tr(f"[WARN] Camp returned a duplicate page for tab {tab['tabIndex']}. Stopping this tab.",
                         f"[WARN] 营地分类 {tab['tabIndex']} 返回重复页面，停止查询该分类。"))
                break
            if oldest < earliest or battles.get("hasMore") in (0, "0"):
                break
            if "hasMore" not in battles and len(batch) < page_size:
                break
            page += 1
    print(tr(f"[INFO] Role {roleId} matched {len(matches)} games in the requested time range.",
             f"[INFO] 角色 {roleId} 在指定时段内匹配到 {len(matches)} 场对局。"))
    return list(matches.values())


def _collect_recent_battles(g4p_client, query_time: float, roleId: str, page_count: int = 5, page_size: int = 30,
                            *, include_team=False, include_classic=True):
    """仅供本地录像和网页的独立近期战绩列表使用。"""
    return _collect_battles_in_windows(
        g4p_client, [(query_time - QUERY_RANGE_SECONDS, query_time)], roleId,
        page_count=page_count, page_size=page_size, include_team=include_team, include_classic=include_classic,
    )


def _fetch_bili_replays(cookie_str: str):
    init(cookie_str)
    return get_replay_list()


def replay_pages(first, *, wanted=None, cancel=None):
    """Expand the first page for manual selection, stopping on short or repeated pages."""
    seen = {}
    page = 1
    rows = first
    while rows:
        if cancel is not None and cancel.is_set():
            raise InterruptedError()
        before = len(seen)
        for row in rows:
            seen.setdefault(str(row["live_key"]), row)
        if len(rows) < 20 or len(seen) == before or (wanted and wanted <= seen.keys()):
            break
        page += 1
        rows = get_replay_list(page=page, page_size=20)
    return list(seen.values())


def _select_target_replays(replays, selected_live_keys):
    if selected_live_keys:
        mapping = {str(r.get("live_key")): r for r in replays}
        selected = []
        for key in selected_live_keys:
            item = mapping.get(str(key))
            if item:
                selected.append(item)
        if not selected:
            raise HighlightPipelineError(tr("The selected replay is missing or has expired.", "所选回放不存在或已过期。"))
        return selected
    return replays[:1]


def _replay_battle_window(replay):
    try:
        start, end = int(replay["start_time"]), int(replay["end_time"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HighlightPipelineError(tr(f"Replay {replay.get('live_key')} has no valid start or end time.",
                                        f"回放 {replay.get('live_key')} 缺少有效的开始或结束时间。")) from exc
    if start <= 0 or end <= start:
        raise HighlightPipelineError(tr(f"Replay {replay.get('live_key')} has an invalid time range.",
                                        f"回放 {replay.get('live_key')} 的时间范围无效。"))
    return start - REPLAY_BATTLE_LOOKBACK_SECONDS, end


_SKIP_REASONS_ZH = {
    "Camp returned no matches for this replay period.": "营地没有返回该时段的战绩。",
    "No Camp match replays could be processed.": "没有可处理的营地对局回放。",
    "No knockdowns or eliminations of human players in this replay.": "回放中没有击倒或淘汰真人对手的记录。",
    "No events matched the epic shots settings in this replay.": "回放中没有符合「超级精彩击杀」筛选条件的事件。",
    "No knockdowns or eliminations in this replay.": "回放中没有击倒或淘汰记录。",
}


def _skipped_replay(live_key, reason):
    print(tr(f"[INFO] Skipping replay {live_key}. {reason}",
             f"[INFO] 跳过回放 {live_key}。{_SKIP_REASONS_ZH.get(reason, reason)}"))
    return {
        "live_key": live_key, "output_dir": "", "success_count": 0, "clip_files": [],
        "failed_messages": [], "description_chunks": [], "skipped_reason": reason,
    }


@contextmanager
def role_client(client, role):
    """A concurrent match has its own role selection, device state and HTTP session."""
    if limit("battle") == 1:
        client.account_manager.game_open_id = role["openid"]
        yield client
        return
    account = copy(client.account_manager)
    account.game_open_id = role["openid"]
    isolated = GpRequestClient(account)
    try:
        yield isolated
    finally:
        isolated.session.close()


def _extract_wonderful_info(g4p_client, battle: dict, role_id: str, *, settings=None, precise=False):
    battle_id = battle["battleId"]
    for attempt in range(1, REPLAY_STATUS_RETRIES + 1):
        replay_data = _call_with_retry(
            tr(f"Prepare match replay {battle_id}", f"准备对局 {battle_id} 的营地回放"),
            lambda: g4p_client.parse_replay_data(battleId=battle_id, role_id=role_id),
        )
        if replay_data.get("reviewStatus") == 3:
            rep_data = _call_with_retry(
                tr(f"Get match details for {battle_id}", f"获取对局 {battle_id} 的回放详情"),
                lambda: g4p_client.get_pubg_replay_data(battle_id),
            )
            # 团竞详情可能没有摘要，但原始回放仍包含个人事件。
            base = rep_data.get("baseInfo") or {}
            team = bool(battle.get("_team") or "团竞" in (battle.get("modeDesc") or ""))
            from auto_cut import _load_replay_json
            from clip_catalog import pack_match
            archive = dict(battle_id=str(battle_id), team=team, baseInfo=base,
                           battle={k: battle[k] for k in ("battleId", "modeDesc", "mapDesc", "teamRank",
                                   "startime", "playTime", "survivalTime", "killingCount", "damageAmount") if k in battle},
                           configs=rep_data.get("configs") or {}, replay=_load_replay_json(rep_data["dataUrl"]))
            info = get_wonderful_times(
                g4p_client.account_manager.game_open_id,
                rep_data['dataUrl'],
                areas=rep_data.get("areas"),
                resources=rep_data.get("configs"),
                mode=battle.get("mapDesc") if team else base.get("modeName") or battle.get("mapDesc"),
                play_time=base.get("playTime") or battle.get("playTime"),
                rank=f"{base.get('teamRank', '-')}/{base['teamCount']}" if base.get("teamCount") else battle.get("teamRank", "-"),
                settings=settings, team=team, precise=precise, archive=archive,
            )
            if info:
                info.update(battle_id=str(battle_id), _camp=pack_match(archive))
                for event in info["events"]:
                    event["battle_id"] = str(battle_id)
            return info
        if attempt < REPLAY_STATUS_RETRIES:
            time.sleep(1)
    raise RuntimeError(tr(f"Timed out waiting for match replay {battle_id}.",
                          f"等待对局 {battle_id} 的营地回放超时。"))


def _normalize_streams(streams: Sequence[dict]) -> list[dict]:
    normalized = []
    for idx, stream in enumerate(streams, start=1):
        try:
            start_time = float(stream["start_time"])
            end_time = float(stream["end_time"])
            stream_url = stream["stream"]
        except KeyError as exc:
            raise HighlightPipelineError(tr(f"Missing stream field: {exc}", f"回放视频流缺少字段 {exc}。")) from exc
        if end_time <= start_time:
            print(tr(f"[WARN] Skipping invalid stream #{idx} ({start_time} - {end_time}).",
                     f"[WARN] 跳过无效的视频流 #{idx}（{start_time} - {end_time}）。"))
            continue
        normalized.append(
            {
                **stream,
                "start_time": start_time,
                "end_time": end_time,
                "stream": stream_url,
            }
        )
    if not normalized:
        raise HighlightPipelineError(tr("No valid video streams found for this replay.", "该回放没有可用的视频流。"))
    normalized.sort(key=lambda s: (s["start_time"], s["end_time"]))
    return normalized


def _build_stream_parts(streams: Sequence[dict], clip_start_time: float, clip_end_time: float):
    parts = []
    gaps = []
    cursor = clip_start_time

    for stream in streams:
        stream_start = float(stream["start_time"])
        stream_end = float(stream["end_time"])
        if stream_end <= cursor:
            continue
        if stream_start > cursor:
            gap_end = min(stream_start, clip_end_time)
            if gap_end > cursor:
                gaps.append((cursor, gap_end))
            cursor = stream_start
        if cursor >= clip_end_time:
            break
        overlap_start = max(cursor, stream_start)
        overlap_end = min(stream_end, clip_end_time)
        if overlap_end <= overlap_start:
            continue
        parts.append(
            {
                "stream": stream,
                "start_time": overlap_start,
                "end_time": overlap_end,
                "start_offset": overlap_start - stream_start,
                "duration": overlap_end - overlap_start,
            }
        )
        cursor = overlap_end
        if cursor >= clip_end_time:
            break

    if cursor < clip_end_time:
        gaps.append((cursor, clip_end_time))

    return parts, gaps


def _clip_is_complete(path: Path, expected_duration: float) -> bool:
    """已存在且 ffprobe 可读出与计划一致的时长才算完整；中断的残片视为缺失需重新下载。"""
    ffprobe = Path(__file__).resolve().parent / "bin" / "ffprobe.exe"
    if not ffprobe.exists():
        ffprobe = Path("ffprobe")
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        result = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0 and abs(float(result.stdout.strip()) - expected_duration) <= 2.0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def _export_highlight_clip(streams: Sequence[dict], replay_start_time: float, start_offset: float, duration: float, output_path: Path, *, cancel=None):
    options = {"cancel": cancel} if cancel is not None else {}
    clip_start_time = replay_start_time + start_offset
    clip_end_time = clip_start_time + duration
    parts, gaps = _build_stream_parts(streams, clip_start_time, clip_end_time)
    if not parts:
        raise HighlightPipelineError(
            f"No video stream covers the clip from {clip_start_time:.3f} to {clip_end_time:.3f}."
        )

    covered_duration = sum(part["duration"] for part in parts)
    if gaps:
        gap_desc = ", ".join(f"{int(s)}-{int(e)}" for s, e in gaps)
        print(tr(f"[WARN] Stream gaps in {output_path.name}: {gap_desc}",
                 f"[WARN] {output_path.name} 的视频流在 {gap_desc} 中断。"))

    if len(parts) == 1 and abs(covered_duration - duration) < 1e-3:
        part = parts[0]
        cut_hls_segment(
            part["stream"]["stream"],
            start=part["start_offset"],
            duration=part["duration"],
            output_path=str(output_path), **options,
        )
        return

    with TemporaryDirectory(dir=output_path.parent, prefix=f".tmp_{output_path.stem}_") as tmp_dir:
        tmp_paths = []
        for idx, part in enumerate(parts, start=1):
            tmp_path = Path(tmp_dir) / f"part_{idx:03d}.mp4"
            cut_hls_segment(
                part["stream"]["stream"],
                start=part["start_offset"],
                duration=part["duration"],
                output_path=str(tmp_path), **options,
            )
            tmp_paths.append(tmp_path)
        concat_mp4_segments(tmp_paths, str(output_path), **options)


def _stream_windows(streams, start, end):
    """同一场回放的连续码流可以一起统计连杀，断播必须重置。"""
    windows = []
    for stream in streams:
        left = max(start, stream["start_time"])
        right = min(end, stream["end_time"])
        if left >= right:
            continue
        if windows and left <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(right, windows[-1][1]))
        else:
            windows.append((left, right))
    return windows


def _download_replay_clips(jobs, streams, start_time, workers, cancel, progress, show_progress):
    """Yield completed job indices. Only downloads and cache checks run on pool threads."""
    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise InterruptedError()

    def download(index):
        check_cancel()
        path, start, duration = jobs[index]
        try:
            if _clip_is_complete(path, duration):
                print(tr(f"[INFO] Reusing verified clip: {path.name}",
                         f"[INFO] 复用已验证的片段 {path.name}"))
            else:
                check_cancel()
                # An interrupted FFmpeg output must never look like a finished cached clip.
                with TemporaryDirectory(dir=path.parent, prefix=".download_") as tmp:
                    pending = Path(tmp) / path.name
                    _export_highlight_clip(streams, start_time, start, duration, pending, cancel=cancel)
                    check_cancel()
                    pending.replace(path)
        except InterruptedError:
            raise
        except Exception as exc:
            return str(exc)
        return None

    def completed():
        if workers == 1:
            for i in range(len(jobs)):
                yield i, download(i)
            return
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="replay") as pool:
            pending = {}
            next_index = 0
            while next_index < len(jobs) or pending:
                check_cancel()
                while next_index < len(jobs) and len(pending) < workers:
                    pending[pool.submit(download, next_index)] = next_index
                    next_index += 1
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    yield pending.pop(future), future.result()

    check_cancel()
    if progress:
        progress(0, len(jobs))
    items = completed()
    if show_progress:
        items = tqdm(items, total=len(jobs), ascii=True, desc=tr("Exporting clips", "导出片段"), unit=tr("clip", "段"))
    for count, result in enumerate(items, 1):
        check_cancel()
        if progress:
            progress(count, len(jobs))
        yield result


def run_highlight_pipeline(show_progress: bool = True, selected_live_keys=None, mode="all", *,
                           super_settings=None, account_paths=None, recent_count=None, progress=None,
                           output_root=None, timing=None, download_workers=1, cancel=None) -> dict:
    if type(download_workers) is not int or not 1 <= download_workers <= 8:
        raise ValueError(tr("Choose 1–8 downloads.", "并行下载数须为 1 至 8。"))
    if not isinstance(mode, str) or mode not in CLIP_MODES:
        raise HighlightPipelineError(tr("Invalid clip mode.", "剪辑模式无效。"))
    settings = None
    if mode == "super":
        try:
            settings = load_settings() if super_settings is None else validate_settings(super_settings)
        except (ValueError, OSError) as exc:
            raise HighlightPipelineError(tr(f"Check your epic shots settings. {exc}",
                                            f"请检查「超级精彩击杀」的筛选设置。{getattr(exc, 'zh', exc)}")) from exc
    suffix = super_suffix(settings) if settings else (timing.suffix(mode) if timing else "") + REPLAY_SUFFIXES[mode]
    print(f"[INFO] {tr('Replay clip mode:', '回放剪辑模式')} {mode_name(mode)}")
    cookie_str = _ensure_cookie()
    try:
        replays = _call_with_retry(tr("Get Bilibili replays", "获取 B 站直播回放"), lambda: _fetch_bili_replays(cookie_str))
    except Exception as exc:
        raise HighlightPipelineError(tr(f"Could not get Bilibili replays: {exc}", f"无法获取 B 站直播回放。{exc}")) from exc
    if not replays:
        raise HighlightPipelineError(tr("No Bilibili replays are available.", "没有可用的 B 站直播回放。"))

    if recent_count is not None:
        if selected_live_keys or type(recent_count) is not int or not 1 <= recent_count <= 20:
            raise HighlightPipelineError(tr("Choose 1–20 recent replays.", "请选择最近 1 至 20 场回放。"))
        target_replays = list(reversed(replays[:recent_count]))
    else:
        if selected_live_keys and account_paths is not None:
            replays = replay_pages(replays, wanted=set(map(str, selected_live_keys)), cancel=cancel)
        target_replays = _select_target_replays(replays, selected_live_keys)
        if account_paths is not None and selected_live_keys and len(target_replays) != len(selected_live_keys):
            raise HighlightPipelineError(tr("Replay list changed. Refresh your selection.", "回放列表已变化，请刷新后重新选择。"))
    windows = [_replay_battle_window(replay) for replay in target_replays]
    for start, end in windows:
        print(tr("[INFO] Camp search from {} to {} (includes {} minutes before the stream)",
                 "[INFO] 查询营地战绩，从 {} 到 {}（含开播前 {} 分钟）").format(
                     f"{datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S}",
                     f"{datetime.fromtimestamp(end):%Y-%m-%d %H:%M:%S}", REPLAY_BATTLE_LOOKBACK_SECONDS // 60))

    matched_battles = []
    queried = False
    interactive = account_paths is None
    if interactive:
        account_paths = list_account_paths()
        if not account_paths and is_g4p_logged_in(LOGIN_INFO_PATH):
            account_paths = [LOGIN_INFO_PATH]
    if not account_paths:
        raise HighlightPipelineError(tr("No G4P account found. Add an account in g4p_accounts/ first.",
                                        "未找到营地账号，请先在 g4p_accounts/ 中添加账号。"))
    def fetch_account(account_path):
        rows = []
        success = False
        try:
            print(tr(f"[INFO] Signing in with G4P account {account_path}...", f"[INFO] 正在登录营地账号 {account_path}…"))
            g4p_client = g4p_login(account_path=account_path, interactive=interactive)
            for role in g4p_client.account_manager.role_list:
                roleId = role["roleId"]
                print(tr(f"[INFO] Looking up matches for role {roleId} by replay time...",
                         f"[INFO] 正在按回放时间查找角色 {roleId} 的战绩…"))
                try:
                    g4p_client.account_manager.game_open_id = role["openid"]
                    for b in _collect_battles_in_windows(
                        g4p_client, windows, roleId=roleId,
                        include_team=bool(settings and settings["team"]["enabled"]),
                        include_classic=not settings or settings["classic"]["enabled"],
                    ):
                        rows.append((b, role, g4p_client))
                    success = True
                except Exception as exc:
                    if not interactive:
                        raise HighlightPipelineError(tr(
                            f"Could not fetch matches for {account_path.stem}. Check the account and try again.",
                            f"未能完整获取 {account_path.stem} 的战绩，请校验账号后重试。")) from exc
                    print(tr(f"[WARN] Could not get matches for role {roleId}. Check the login status. {exc}",
                             f"[WARN] 无法获取角色 {roleId} 的战绩，请检查登录状态。{exc}"))
        except Exception as exc:
            if not interactive:
                if isinstance(exc, HighlightPipelineError):
                    raise
                raise HighlightPipelineError(tr(
                    f"Check the Camp account {account_path.stem} in Accounts.",
                    f"无法登录营地账号 {account_path.stem}，请在账号管理中校验或重新扫码。")) from exc
            print(tr(f"[WARN] G4P sign-in failed for {account_path}: {exc}", f"[WARN] 营地账号 {account_path} 登录失败。{exc}"))
        return rows, success

    for rows, success in run_stage("battle", fetch_account, account_paths, cancel=cancel):
        matched_battles.extend(rows)
        queried |= success
    if not queried:
        raise HighlightPipelineError(tr("Could not get Camp matches. Check the account login status.",
                                        "无法获取营地战绩，请检查账号登录状态。"))

    total_success = 0
    summary_failed = []
    all_clip_files = []
    replay_results = []

    for current_replay, (window_start, window_end) in zip(target_replays, windows):
        live_key = str(current_replay["live_key"])
        candidates = [row for row in matched_battles if window_start <= int(row[0]["startime"]) < window_end]
        if not candidates:
            replay_results.append(_skipped_replay(live_key, "Camp returned no matches for this replay period."))
            continue

        # 按场次获取下载链接，避免批量导出时后续录像的链接过早到期。
        streams = _call_with_retry(
            tr(f"Get streams for replay {current_replay['live_key']}", f"获取回放 {live_key} 的视频流"),
            lambda: get_streams(current_replay),
        )
        streams = _normalize_streams(streams)
        if len(streams) > 1:
            print(tr(f"[INFO] Found {len(streams)} streams. Clips will be joined by timestamp.",
                     f"[INFO] 找到 {len(streams)} 段视频流，将按时间戳拼接片段。"))
        output_dir = (Path(output_root) if output_root else CLIP_ROOT) / f"{live_key}{suffix}"

        start_time = max(int(current_replay["start_time"]), min(s["start_time"] for s in streams))
        end_time = min(window_end, max(s["end_time"] for s in streams))
        coverage = _stream_windows(streams, start_time, end_time)
        print(tr(f"[INFO] Replay {live_key} | Matches {len(candidates)}",
                 f"[INFO] 回放 {live_key} | 匹配到 {len(candidates)} 场对局"))
        wonderful_infos = []
        def fetch_detail(candidate):
            b, role, client = candidate
            try:
                with role_client(client, role) as active:
                    return _extract_wonderful_info(active, b, role["roleId"], settings=settings)
            except InterruptedError:
                raise
            except Exception as exc:
                print(tr(f"[WARN] Skipping match {b['battleId']}: {exc}", f"[WARN] 跳过对局 {b['battleId']}。{exc}"))
                return None

        def match_progress(done, total):
            if limit("battle") > 1:
                print(tr(f"[INFO] Checked matches {done}/{total}", f"[提示] 已核对对局 {done}/{total}"))

        if show_progress and limit("battle") == 1:
            details = map(fetch_detail, _progress(candidates, True, desc=tr("Finding highlights", "查找精彩镜头"),
                                                  unit=tr("match", "场")))
        else:
            details = run_stage("battle", fetch_detail, candidates, progress=match_progress, cancel=cancel)
        for info in details:
            if info:
                # 开播前的余量只用于找对局。切点必须有实际码流覆盖，不能落在断播间隙。
                events = []
                for left, right in coverage:
                    batch = [e for e in info["events"]
                             if (mode != "human" or e.get("target_is_ai") is False)
                             and isinstance(e.get("event_ts"), datetime)
                             and left <= e["event_ts"].timestamp() < right]
                    if settings:
                        batch = select_events(batch, settings, team=info.get("team", False))
                    elif timing:
                        timing.apply(batch)
                    if settings or timing:
                        for event in batch:
                            event["stream_bounds"] = (left - start_time, right - start_time)
                    events.extend(batch)
                wonderful_infos.append({**info, "events": events})

        merged_clips, description_chunks = preprocess_wonderful(
            wonderful_infos,
            start_time,
            end_time,
            pad_before=BEFORE, pad_after=AFTER,
            include_events=True,
        )
        if not merged_clips:
            if not wonderful_infos:
                reason = "No Camp match replays could be processed."
            elif mode == "human":
                reason = "No knockdowns or eliminations of human players in this replay."
            elif settings:
                reason = "No events matched the epic shots settings in this replay."
            else:
                reason = "No knockdowns or eliminations in this replay."
            replay_results.append(_skipped_replay(live_key, reason))
            continue

        output_dir.mkdir(parents=True, exist_ok=True)
        if settings:
            (output_dir / "super_settings.json").write_text(
                json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        exported = []
        from clip_catalog import archive_clips, catalog, save_matches
        cursor = 0.0
        failed_current = []
        clip_files_current = []
        jobs = []
        names = set()
        for index, seg in enumerate(merged_clips):
            start = round(seg["start"], 3)
            duration = round(seg["end"] - seg["start"], 3)
            name = clip_filename(start_time + start, duration, seg["events"])
            if name in names:
                # Subsecond cuts can share a rounded timestamp, duration and target.
                prefix, label = name.rsplit("_", 1)
                name = f"{prefix}_{index}_{label}"
            names.add(name)
            jobs.append((output_dir / name, start, duration))

        report = (lambda done, total: progress(live_key, done, total)) if progress else None
        errors = {}
        for i, error in _download_replay_clips(jobs, streams, start_time, download_workers, cancel, report, show_progress):
            if error is None:
                try:
                    save_matches(output_dir, wonderful_infos, merged_clips[i]["events"])
                except Exception as exc:
                    error = str(exc)
            if error is not None:
                errors[i] = error
                print(tr(f"[WARN] Could not export {jobs[i][0].name}: {error}",
                         f"[WARN] 无法导出片段 {jobs[i][0].name}。{error}"))

        # The manifest, timeline and merge inputs must follow replay order, not completion order.
        for i, (output_path, _, duration) in enumerate(jobs):
            if i in errors:
                msg = f"Could not export {output_path.name}: {errors[i]}"
                failed_current.append(msg)
                summary_failed.append(msg)
                continue
            exported.append({**merged_clips[i], "file": output_path.name, "duration": duration, "edited_start": cursor})
            cursor += duration
            clip_files_current.append(str(output_path.resolve()))

        # 保留旧片段供断点续传，合并只用本次实际导出的文件。
        (output_dir / "replay_clips.json").write_text(
            json.dumps([seg["file"] for seg in exported], ensure_ascii=False, indent=2), encoding="utf-8")
        timeline = None
        if exported:
            index = archive_clips(output_dir, exported, wonderful_infos, start_time, mode,
                                  upload_start=int(current_replay["start_time"]))
            catalog(output_dir, write=True, files=[output_dir / name for name in index["clips"]])
            timeline = write_timeline(
                output_dir, exported, title=f"Bilibili replay {live_key}", start=start_time,
                duration=end_time - start_time, clock="直播回放时间", mode=mode, replay=True,
                match_count=sum(bool(m["events"]) for m in wonderful_infos))
            print(f"[OK] {tr('Timeline:', '时间对照表')} {timeline.resolve()}")
        total_success += len(exported)
        all_clip_files.extend(clip_files_current)
        replay_results.append({
            "live_key": live_key,
            "start_time": int(current_replay["start_time"]),
            "output_dir": str(output_dir.resolve()),
            "timeline_path": str(timeline.resolve()) if timeline else "",
            "success_count": len(exported),
            "clip_files": clip_files_current,
            "failed_messages": failed_current,
            "description_chunks": description_chunks,
        })


    return {
        "mode": mode,
        "success_count": total_success,
        "failed_messages": summary_failed,
        "clip_files": all_clip_files,
        "live_keys": [entry["live_key"] for entry in replay_results],
        "replay_results": replay_results,
    }


HTML_PAGE_PATH = Path(__file__).parent / "web" / "index.html"

app = FastAPI(title="G4P Highlights API")


@app.get("/", response_class=HTMLResponse)
async def index():
    if not HTML_PAGE_PATH.exists():
        raise HTTPException(status_code=500, detail="缺少前端页面文件 web/index.html")
    return HTML_PAGE_PATH.read_text(encoding="utf-8")



_qq_login_lock = asyncio.Lock()


def resolve_account_path():
    """网页状态和战绩查询使用最近更新的账号，兼容旧版单账号文件。"""
    logged_in = [path for path in list_account_paths() if is_g4p_logged_in(path)]
    if logged_in:
        return max(logged_in, key=lambda p: p.stat().st_mtime if p.exists() else 0)
    if is_g4p_logged_in(LOGIN_INFO_PATH):
        return LOGIN_INFO_PATH
    return None


def _account_login_type(account_path):
    try:
        account = get_account_manager(path=account_path)
        return account.login_type if account.login_type in ("wx", "qq") else "wx"
    except Exception:
        return "wx"


@app.get("/api/status")
async def get_status():
    try:
        account_path = resolve_account_path()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"检测登录状态失败：{exc}") from exc
    return {
        "logged_in": account_path is not None,
        "account": account_path.stem if account_path else None,
        "login_type": _account_login_type(account_path) if account_path else None,
    }


@app.post("/api/qq/login")
async def qq_login(request: Request):
    # 网页只负责发起操作，扫码确认留在运行程序的这台电脑上。
    if (not request.client or request.client.host not in ("127.0.0.1", "::1")
            or request.url.hostname not in ("127.0.0.1", "localhost", "::1")
            or request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}"):
        raise HTTPException(status_code=403, detail="请在本机打开页面后登录。")
    if _qq_login_lock.locked():
        raise HTTPException(status_code=409, detail="已有 QQ 扫码任务，请先完成或等待超时。")

    def _work():
        path = make_account_path("qq")
        account = get_account_manager(path=path, login_type="qq")
        if account.login_info and account.login_type != "qq":
            raise HTTPException(status_code=409, detail="账号名 qq 已被占用，请通过账号管理器指定其他名称。")
        qq_qr_login_flow(GpRequestClient(account), account)

    async with _qq_login_lock:
        try:
            await run_in_threadpool(_work)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail="QQ 登录未完成，请在本机终端核对后重试。") from exc
    return {"ok": True}


@app.get("/api/super-settings")
async def get_super_settings():
    try:
        return dict(settings=load_settings(), defaults=DEFAULTS, groups=GROUPS, fields=FIELDS,
                    weapon_groups=WEAPON_GROUPS, weapon_labels=WEAPON_LABELS)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=f"Check your epic shots settings in menu option 11. {exc}") from exc


@app.post("/api/super-settings")
async def set_super_settings(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Send the settings as JSON.")
    try:
        return dict(settings=save_settings(await request.json()))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not save settings. Check folder permissions.") from exc


@app.post("/api/run")
async def run_pipeline_api(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    selected_keys = None
    mode = "all"
    if isinstance(payload, dict):
        mode = payload.get("mode", "all")
        raw_keys = payload.get("live_keys")
        if isinstance(raw_keys, list):
            selected_keys = [str(k) for k in raw_keys if k]
    try:
        options = {"super_settings": payload["super_settings"]} if mode == "super" and "super_settings" in payload else {}
        result = await run_in_threadpool(run_highlight_pipeline, True, selected_keys, mode, **options)
    except HighlightPipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"服务器内部错误：{exc}") from exc
    return {"status": "ok", "result": result}


@app.get("/api/battles")
async def get_recent_battles():
    def _work():
        account_path = resolve_account_path()
        if account_path is None:
            raise HTTPException(status_code=401, detail="请先登录游戏账号，再查询战绩。")
        g4p_client = g4p_login(account_path=account_path, interactive=False)
        roles = [i['roleId'] for i in g4p_client.account_manager.role_list]
        battles = []
        for roleId in roles:
            battles.extend(_collect_recent_battles(g4p_client, time.time(), roleId=roleId))
        for battle in battles:
            battle["modeLabel"] = camp_label(battle.get("modeDesc"))
            battle["mapLabel"] = camp_label(battle.get("mapDesc"))
        return {"count": len(battles), "battles": battles}

    try:
        return await run_in_threadpool(_work)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="获取对局失败，请检查账号登录状态。") from exc


@app.get("/api/replays")
async def get_recent_replays():
    def _work():
        cookie_str = _ensure_cookie()
        replays = [{**r, "live_key": str(r["live_key"])} for r in _fetch_bili_replays(cookie_str)]
        return {"count": len(replays), "replays": replays}

    try:
        return await run_in_threadpool(_work)
    except HighlightPipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"获取 B 站录像失败：{exc}") from exc



@app.get("/api/clips")
async def list_clips():
    clip_dir = CLIP_ROOT
    if not clip_dir.exists():
        return {"clips": []}
    clips = []
    for file in clip_dir.rglob("*.mp4"):
        clips.append({
            "name": file.name,
            "relative_path": str(file.relative_to(clip_dir)),
            "mtime": int(file.stat().st_mtime),
        })
    clips.sort(key=lambda x: x["mtime"], reverse=True)
    return {"clips": clips}


@app.get("/clip-files/{relative_path:path}")
async def serve_clip(relative_path: str):
    clip_dir = CLIP_ROOT.resolve()
    clip_path = (clip_dir / relative_path).resolve()
    if clip_dir not in clip_path.parents or not clip_path.is_file():
        raise HTTPException(status_code=404, detail="clip not found")
    if clip_path.suffix.lower() != ".mp4":
        raise HTTPException(status_code=400, detail="unsupported file type")
    return FileResponse(clip_path)
if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    host = os.getenv("HIGHLIGHT_HOST", "127.0.0.1")
    port = int(os.getenv("HIGHLIGHT_PORT", "8000"))
    visible_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"[INFO] 本地 Web 服务启动，浏览器访问 http://{visible_host}:{port} 点击按钮即可导出。")
    uvicorn.run(app, host=host, port=port)






