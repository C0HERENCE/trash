"""一键菜单的本地视频入口，独立于 B 站直播回放下载流程。"""
from __future__ import annotations

import hashlib
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path

import requests
from bilibili_api import sync

from bilibili import bili_login
from bilibili.bili_auth import cookie_str_from_credential, load_credential
from bilibili.replay_section import add_replay
from clip_labels import CLOCK_LABELS, CLIP_MODES, LEGACY_REPLAY_SUFFIXES, REPLAY_SUFFIXES, format_time, write_timeline
from g4p_accounts import list_account_paths, make_account_path
from g4p_battles import g4p_login, login_flow
from game_for_peace.account import get_account_manager
from game_for_peace.gp_client import GpRequestClient
from local_media import align_events, inspect_recording, match_by_intervals, render
from main import role_client, _collect_battles_in_windows, _collect_recent_battles, _extract_wonderful_info
from super_settings import load_settings, super_suffix
from processing_limits import run_stage
from ui_language import mode_name, tr


def choose_video():
    try:
        from tkinter import filedialog
    except ImportError:
        return input(tr("Enter the local video path (press Enter to cancel): ",
                        "请输入本地视频路径（直接回车取消）> ")).strip().strip('"')
    return filedialog.askopenfilename(
        title=tr("Select a game recording", "选择游戏录像"),
        filetypes=[(tr("Video files", "视频文件"), "*.mp4 *.mkv *.flv *.mov *.ts *.m4v"),
                   (tr("All files", "所有文件"), "*.*")])


def _camp_client(path):
    try:
        return g4p_login(account_path=path)
    except RuntimeError as exc:
        if str(exc) != "role list missing":
            raise
        print(tr(f"[INFO] Camp sign-in expired for {path.name}. Scan the code with the matching account.",
                 f"[提示] {path.name} 的营地登录已过期，请用对应账号扫码。"))
        account = get_account_manager(path=path)
        login_flow(GpRequestClient(account), account)
        return g4p_login(account_path=path)


def _survival(battle):
    fields = str(battle.get("survivalTime", "")).split(":")
    if len(fields) not in (2, 3) or not all(x.isdigit() for x in fields):
        return 3600
    return sum(int(x) * 60 ** i for i, x in enumerate(reversed(fields)))


def _manual_keys(candidates):
    keys = [key for key, (_, _, battle) in candidates.items() if str(battle.get("killingCount")) != "0"]
    keys.sort(key=lambda key: int(candidates[key][2]["startime"]), reverse=True)
    if not keys:
        raise ValueError(tr("No recent eliminations available for calibration. Check your Camp account and game modes.",
                            "近期没有可用于校准的淘汰记录，请检查营地账号和玩法设置。"))
    return keys


def _choose_manual_battle(candidates):
    keys = _manual_keys(candidates)
    print(tr("\nSelect the Camp match with your first recorded elimination. Newest matches appear first.",
             "\n请选择录像中首次淘汰所在的营地对局，最近的对局排在前面。"))
    shown = 0
    while True:
        for key in keys[shown:shown + 20]:
            _, role, battle = candidates[key]
            shown += 1
            start = datetime.fromtimestamp(int(battle["startime"]))
            print(f"  [{shown}] {start:%Y-%m-%d %H:%M:%S}  {role['roleName']}  "
                  f"{battle.get('modeDesc') or ''} {battle.get('mapDesc') or ''}  "
                  f"{tr('Eliminations', '淘汰')} {battle.get('killingCount', '?')}  "
                  f"{tr('Survival time', '存活时间')} {battle.get('survivalTime') or '-'}")
        more = tr(", N for older matches", "，N 查看更早的对局") if shown < len(keys) else ""
        while True:
            choice = input(tr(f"Select match 1-{shown}{more}, or 0 to go back > ",
                              f"输入对局序号 1-{shown}{more}，0 返回 > ")).strip().lower()
            if choice in ("", "0"):
                return None
            if choice == "n" and shown < len(keys):
                break
            if choice.isdecimal() and 1 <= int(choice) <= shown:
                return keys[int(choice) - 1]
            print(tr("[WARN] Enter a match number from the list.", "[提示] 请输入列表中的对局序号。"))


def _calibrate(rec, key, info, values=None):
    # 对应画面累计数，先按整局淘汰排序，再应用真人或精彩镜头筛选。
    kills = sorted(e["event_ts"] for e in info["events"] if e["type"] == "淘汰")
    if not kills:
        raise ValueError(tr("This match has no eliminations to use for calibration.", "本局没有可用于校准的淘汰记录。"))
    if values is not None:
        seconds, number = values
        if not 0 <= seconds < rec.duration or type(number) is not int or not 1 <= number <= len(kills):
            raise ValueError(tr("Invalid calibration time or elimination number.", "校准时间或淘汰序号超出范围。"))
    else:
        print(tr(f"Video length {rec.duration:.3f} seconds. Total eliminations in this match {len(kills)}. "
                 "Bots count. Knockdowns do not. Press Enter to cancel.",
                 f"录像时长 {rec.duration:.3f} 秒。本局共 {len(kills)} 次淘汰，含人机，不计击倒。直接回车取消。"))
        while True:
            value = input(tr("Seconds from the start of the video to your first recorded elimination (e.g. 7.316) > ",
                             "从录像开头算，第一次淘汰出现在第几秒（例如 7.316）> ")).strip()
            if not value:
                return False
            try:
                seconds = float(value)
                if 0 <= seconds < rec.duration:
                    break
            except ValueError:
                pass
            print(tr(f"[WARN] Enter a time in seconds, at least 0 and less than {rec.duration:g}.",
                     f"[提示] 请输入大于等于 0 且小于 {rec.duration:g} 的秒数。"))
        while True:
            value = input(tr(f"Elimination number in this match (1-{len(kills)}). "
                             "If the counter went from 4 to 5, enter 5 > ",
                             f"这是本局第几次淘汰（1-{len(kills)}，计数从 4 变为 5 就填 5）> ")).strip()
            if not value:
                return False
            if value.isdecimal() and 1 <= int(value) <= len(kills):
                number = int(value)
                break
            print(tr("[WARN] Enter a valid elimination number for this match.", "[提示] 请输入本局有效的淘汰序号。"))
    rec.start = round(kills[number - 1].timestamp() - seconds, 6)
    rec.calibration = dict(role_id=key[0], battle_id=key[1], video_seconds=seconds, kill_number=number)
    print(tr(f"[OK] Matched {seconds:g} seconds in the video to elimination #{number}. "
             "This offset applies to the entire continuous recording.",
             f"[成功] 录像第 {seconds:g} 秒对应本局第 {number} 次淘汰，整段连续录像将按此时间差剪辑。"))
    return True


def camp_matches(rec, *, settings=None, account_paths=None, manual_prompt=None):
    manual = rec.clock == "手动校准"
    end = rec.start + rec.duration
    candidates = {}
    paths = (list_account_paths() or [make_account_path("1")]) if account_paths is None else account_paths
    def fetch_account(path):
        rows = {}
        client = (_camp_client(path) if account_paths is None else
                  g4p_login(account_path=path, interactive=False))
        for role in client.account_manager.role_list:
            client.account_manager.game_open_id = role["openid"]
            options = dict(include_team=settings["team"]["enabled"],
                           include_classic=settings["classic"]["enabled"]) if settings else {}
            if manual:
                # 转存或中途开录的文件可能没有任何可信日期，直接按营地分页查找。
                battles = _collect_battles_in_windows(client, [(0, time.time() + 10)], role["roleId"],
                                                      page_count=5, **options)
            else:
                battles = _collect_recent_battles(client, end + 10, role["roleId"], **options)
            for battle in battles:
                if manual and "地铁" in str(battle.get("modeDesc")):
                    continue
                key = (str(role["roleId"]), str(battle["battleId"]))
                rows[key] = (client, role, battle)
        return rows

    for rows in run_stage("battle", fetch_account, paths):
        candidates.update(rows)

    details = {}

    def detail(key):
        if key in details:
            return details[key]
        client, role, battle = candidates[key]
        print(tr(f"[INFO] Checking role {role['roleId']} at {battle.get('playTime')}  "
                 f"Eliminations {battle.get('killingCount')}",
                 f"[提示] 正在核对角色 {role['roleId']} 的对局  {battle.get('playTime')}  "
                 f"淘汰 {battle.get('killingCount')}"))
        options = dict(settings=settings) if settings else {}
        if manual:
            options["precise"] = True
        with role_client(client, role) as active:
            info = _extract_wonderful_info(active, battle, role["roleId"], **options)
        if not info:
            raise ValueError(tr("Camp returned no replay events for this role. Try again later.",
                                "营地未返回该角色的回放事件，请稍后重试。"))
        count = str(battle.get("killingCount", ""))
        if count.isdigit() and sum(e["type"] == "淘汰" for e in info["events"]) != int(count):
            raise ValueError(tr("The replay and Camp elimination counts differ. Select the video again later.",
                                "回放中的淘汰数与营地战绩不符，请稍后重新选择录像。"))
        info.update(role=role["roleName"], battle_id=key[1],
                    result={k: battle.get(k) for k in ("modeDesc", "mapDesc", "teamRank",
                            "survivalTime", "killingCount", "damageAmount", "playTime")})
        return info

    anchor = None
    if manual:
        values = None
        if manual_prompt:
            keys = _manual_keys(candidates)
            choice = manual_prompt(rec.duration, [candidates[k][1:] for k in keys])
            if choice is None:
                return []
            index, seconds, number = choice
            if type(index) is not int or not 0 <= index < len(keys):
                raise ValueError(tr("Select a match.", "请选择对局。"))
            anchor, values = keys[index], (seconds, number)
        else:
            anchor = _choose_manual_battle(candidates)
        if anchor is None:
            return []
        details[anchor] = detail(anchor)
        if not _calibrate(rec, anchor, details[anchor], values):
            return []
        end = rec.start + rec.duration
    elif rec.clock in ("文件时间估算", "视频创建时间"):
        # 转存文件的修改时间可能与录制无关。用近期战绩检验画面中的淘汰序列。
        epochs = []
        keys = []
        for key, (_, _, battle) in candidates.items():
            count = str(battle.get("killingCount", ""))
            if not battle.get("_team") and count.isdigit() and int(count) >= 5:
                keys.append(key)
        for key, info in zip(keys, run_stage("battle", detail, keys)):
            details[key] = info
            epochs.extend(e["event_ts"].timestamp() for e in info["events"] if e["type"] == "淘汰")
        match_by_intervals(rec, epochs)
        end = rec.start + rec.duration

    matches = []
    eligible = []
    for key, (_, _, battle) in candidates.items():
        if anchor and key[0] != anchor[0]:
            continue
        start = int(battle["startime"])
        finish = start + _survival(battle)
        if key != anchor and (start >= end or finish + 60 < rec.start):
            continue
        eligible.append((key, start, finish))
    for (key, start, finish), info in zip(eligible, run_stage("battle", detail, [row[0] for row in eligible])):
        if not any(rec.start <= e["event_ts"].timestamp() < end for e in info["events"]):
            continue
        if any(start < prev_end and prev_start < finish and who != key[0]
               for prev_start, prev_end, who, _ in matches):
            raise ValueError(tr("Matches for multiple roles overlap. Cannot identify the recorded role.",
                                "多个角色的对局时间重叠，无法确定录像中的角色。"))
        matches.append((start, finish, key[0], info))
    if not matches:
        if settings:
            raise ValueError(tr("No Camp events matched this recording. Check your account, recording time and filters.",
                                "没有匹配这段录像的营地事件，请检查账号、录制时间和筛选条件。"))
        raise ValueError(tr("No matching knockdowns or eliminations. Check the Camp account, match availability and recording time.",
                            "没有匹配的击倒或淘汰，请检查营地账号、录制时间和对局回放是否可用。"))
    return [m[-1] for m in sorted(matches, key=lambda m: m[0])]


def _write_timeline(folder, rec, segments, matches, *, mode="all"):
    write_timeline(folder, segments, title=rec.path.name, start=rec.start, duration=rec.duration,
                   clock=rec.clock, match_count=len(matches), mode=mode)


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _write(path, data):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def _output_folder(source, fingerprint, *, mode="all", settings=None, calibration=None, account_paths=None,
                   output_root=None, timing=None):
    # 都剪辑沿用旧目录，保留旧版成片和投稿回执。
    root = Path(output_root) if output_root else source.parent
    stem = source.stem + (REPLAY_SUFFIXES["human"] if mode == "human" else "")
    if mode == "super":
        stem += super_suffix(settings or load_settings())
    if timing:
        stem += timing.suffix(mode)
    if account_paths is not None:
        # 切换营地账号后不能复用另一组角色的自动剪辑或投稿回执。
        ids = sorted(str(get_account_manager(path=p).login_info["userId"]) for p in account_paths)
        stem += "_camp_" + hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:10]
    if calibration:
        identity = json.dumps(calibration, sort_keys=True).encode("utf-8")
        stem += "_manual_" + hashlib.sha256(identity).hexdigest()[:12]
    elif mode == "human" and account_paths is None and not timing:
        legacy_stem = source.stem + LEGACY_REPLAY_SUFFIXES["human"]
        for name in (legacy_stem, f"{legacy_stem}_{fingerprint[:10]}"):
            legacy = root / name
            if legacy.is_dir() and any(
                _read(legacy / file).get("source_sha256") == fingerprint
                for file in ("bilibili_receipt.json", "local_plan.json")
            ):
                return legacy
    folder = root / stem
    if not folder.exists():
        return folder
    receipt = _read(folder / "bilibili_receipt.json")
    known = _read(folder / "local_plan.json").get("source_sha256") or receipt.get("source_sha256")
    if known == fingerprint:
        return folder
    if not calibration and mode == "all" and not known and receipt.get("bvid"):
        # 旧回执没有原片哈希。通过首段的绝对时间和相对切点核实场次，
        # 不能仅凭录制工具每天重复使用的文件名跳过新一局。
        segments = _read(folder / "check" / "plan.json").get("segments", [])
        if segments:
            first = segments[0]
            recorded = int(first["file"].split("_")[1]) - first["start"]
            if abs(inspect_recording(source).start - recorded) < 2:
                return folder
    return root / f"{stem}_{fingerprint[:10]}"


def _prepare(source, folder, fingerprint, *, mode="all", settings=None, manual_input=None, account_paths=None, timing=None):
    options = dict(settings=settings) if settings else {}
    if manual_input:
        rec, matches = manual_input
    else:
        rec = inspect_recording(source)
        matches = camp_matches(rec, account_paths=account_paths, **options)
    print(f"{tr('[INFO]', '[提示]')} {tr(CLOCK_LABELS.get(rec.clock, rec.clock), rec.clock)} | "
          f"{tr('Start', '开录时间')} {datetime.fromtimestamp(rec.start):%Y-%m-%d %H:%M:%S} | "
          f"{tr('Duration', '时长')} {format_time(rec.duration)}")
    if timing:
        options["timing"] = timing
    segments = align_events(rec, matches, mode=mode, **options)
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".local_cut_") as temp:
        work = Path(temp) / "result"
        work.mkdir()
        merged = render(rec, segments, work)
        _write_timeline(work, rec, segments, matches, mode=mode)
        _write(work / "camp_events.json", [{k: v for k, v in m.items() if k != "_camp"} for m in matches])
        plan = dict(source=source.name, source_sha256=fingerprint, mode=mode, start_time=rec.start, clock=rec.clock,
                    duration=round(sum(s["duration"] for s in segments), 6),
                    segments=segments, sha256=_sha256(merged))
        if settings:
            plan["super_settings"] = settings
        if manual_input:
            plan["calibration"] = rec.calibration
        _write(work / "local_plan.json", plan)
        from clip_catalog import archive_clips, catalog
        archive_clips(work, segments, matches, rec.start, mode, local=True)
        catalog(work, movie=merged, write=True, files=[work / s["file"] for s in segments])
        for name in ("audio.ffgraph", "input.ffconcat"):
            (work / name).unlink(missing_ok=True)
        # 最后统一移交这一轮的输出，避免残留旧片段参加合并。
        # Windows 的媒体索引偶尔仍持有刚生成的文件，短暂重试同一次原子移交。
        for attempt in range(4):
            try:
                work.rename(folder)
                break
            except PermissionError:
                if attempt == 3 or folder.exists():
                    raise
                time.sleep(.15 * (attempt + 1))
    return plan


def _credential(*, interactive=True):
    cred = load_credential()
    if cred and cred.bili_jct and sync(cred.check_valid()):
        return cred
    if not interactive:
        raise ValueError(tr("Sign in to Bilibili in Accounts. The edited file is saved.",
                            "成片已保留，请到账号管理中重新登录 B 站。"))
    if bili_login.main() != 0:
        raise ValueError(tr("Bilibili sign-in failed. The edited video was saved. Select the same source to resume.",
                            "B 站登录失败，成片已保存。重新选择同一原片可继续投稿。"))
    cred = load_credential()
    if not cred or not cred.bili_jct:
        raise ValueError(tr("Missing Bilibili upload credentials.", "缺少 B 站投稿凭据。"))
    return cred


def _archives(cred, title):
    response = requests.get("https://member.bilibili.com/x/web/archives",
                            params={"pn": 1, "ps": 30, "status": "is_pubing,pubed,not_pubed", "keyword": title},
                            headers={"Cookie": cookie_str_from_credential(cred),
                                     "Referer": "https://member.bilibili.com/",
                                     "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                            timeout=20, allow_redirects=False)
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 0 or "arc_audits" not in (payload.get("data") or {}):
        raise ValueError(tr("Could not verify the Bilibili upload history. The edited video was saved. Try again later.",
                            "无法核对 B 站投稿记录，成片已保存，请稍后重试。"))
    return [item for item in payload["data"]["arc_audits"] if item["Archive"]["title"] == title]


class LocalSubmission:
    """只保护本地任务。分块传输失败可换线，一旦提交稿件则先核对回执。"""

    def __init__(self, folder, plan, *, interactive=True, title=None):
        from output_settings import upload_title
        self.credential = _credential(interactive=interactive)
        self.plan = plan
        self.receipt = folder / "bilibili_receipt.json"
        self.pending = folder / "submit_pending.json"
        self.title = _read(self.pending).get("title") or upload_title(title, plan["start_time"])

    def ready(self):
        rows = _archives(self.credential, self.title)
        if self.pending.exists():
            cid = _read(self.pending).get("cid")
            for item in rows:
                if cid and str(cid) in {str(c) for c in (item.get("cid_list") or [])}:
                    self.save(item["Archive"])
                    return False
            raise ValueError(tr("The last submission has no confirmed receipt. Check Creator Center before uploading again.",
                                "上次投稿尚未收到确认回执，请先到创作中心核实，避免重复投稿。"))
        for item in rows:
            archive = item["Archive"]
            if abs(int(archive.get("duration") or 0) - self.plan["duration"]) <= 1:
                print(tr("[WARN] A video with the same title and similar duration already exists. Skipping upload. ",
                         "[提示] 已有同名且时长相近的稿件，已跳过投稿。 ")
                      + f"https://www.bilibili.com/video/{archive['bvid']}/")
                return False
        return True

    def before_submit(self, data):
        # 只记录稿件 CID，不把凭据或完整请求写入本地文件。
        cid = data[0]["videos"][0]["cid"]
        with self.pending.open("x", encoding="utf-8") as f:
            json.dump({"cid": cid, "title": self.title, "mode": self.plan.get("mode", "all")}, f, ensure_ascii=False)

    def save(self, result):
        if not isinstance(result, dict) or not result.get("bvid") or not result.get("aid"):
            raise ValueError(tr("Bilibili returned an incomplete submission ID. Check Creator Center.",
                                "B 站返回的稿件编号不完整，请到创作中心核实。"))
        url = f"https://www.bilibili.com/video/{result['bvid']}/"
        _write(self.receipt, dict(title=self.title, url=url, bvid=result["bvid"], aid=result["aid"],
                                 cid=_read(self.pending).get("cid"), file="clips_all.mp4", mode=self.plan.get("mode", "all"),
                                 source_sha256=self.plan["source_sha256"], sha256=self.plan["sha256"],
                                 submitted_at=datetime.now().astimezone().isoformat(timespec="seconds")))
        self.pending.unlink(missing_ok=True)
        print(tr(f"[OK] Bilibili accepted the submission: {url}", f"[成功] B 站已接收投稿。 {url}"))


def run(source, template, upload, *, mode="all", manual=False, account_paths=None, manual_prompt=None, on_output=None,
        output_root=None, timing=None):
    if mode not in CLIP_MODES:
        raise ValueError(tr("Invalid local clip mode.", "本地视频剪辑模式无效。"))
    source = Path(source).resolve(strict=True)
    if not source.is_file():
        raise ValueError(tr("Select a video file.", "请选择视频文件。"))
    if (source.name == "clips_all.mp4" or source.name.startswith("clip_")) and (
            (source.parent / "local_plan.json").exists() or (source.parent / "bilibili_receipt.json").exists()):
        raise ValueError(tr("This is an edited video. Select the original recording.",
                            "所选视频已经剪辑过，请选择原始录像。"))
    stat = source.stat()
    settings = load_settings() if mode == "super" else None
    options = dict(settings=settings) if settings else {}
    print(f"{tr('[INFO] Local video', '[提示] 本地录像')} {source} | {tr('Mode', '剪辑模式')} {mode_name(mode)}")
    manual_input = None
    calibration = None
    if manual:
        rec = inspect_recording(source, manual=True)
        matches = camp_matches(rec, account_paths=account_paths, manual_prompt=manual_prompt, **options)
        if not matches:
            return 0
        manual_input = (rec, matches)
        calibration = rec.calibration
    if timing and mode != "super":
        options["timing"] = timing
    fingerprint = _sha256(source)
    folder = _output_folder(source, fingerprint, mode=mode, calibration=calibration, account_paths=account_paths,
                            output_root=output_root, **options)
    folder.parent.mkdir(parents=True, exist_ok=True)
    plan = _read(folder / "local_plan.json")
    receipt = _read(folder / "bilibili_receipt.json")
    if plan and plan.get("calibration") != calibration:
        raise ValueError(tr("The saved video uses different calibration settings. Upload skipped.",
                            "已有成片的校准信息与本次选择不符，已跳过投稿。"))
    if settings and plan and (not plan.get("super_settings") or
                              super_suffix(plan["super_settings"]) != super_suffix(settings)):
        raise ValueError(tr("The saved video uses different epic shots settings. Upload skipped.",
                            "已有成片的「超级精彩击杀」设置与本次选择不符，已跳过投稿。"))
    for record in (plan, receipt, _read(folder / "submit_pending.json")):
        if record and (record.get("mode", "all") != mode or record.get("source_sha256", fingerprint) != fingerprint):
            raise ValueError(tr(f"Source or clip mode mismatch. To avoid an unintended upload, check {folder}",
                                f"原片或剪辑模式不符，已停止投稿。请检查目录 {folder}"))
    if upload is not None and receipt.get("bvid"):
        print(tr("[INFO] Already submitted. Skipping upload. ", "[提示] 已投稿，跳过重复上传。 ")
              + f"https://www.bilibili.com/video/{receipt['bvid']}/")
        return 0
    if upload is not None and (not template.get("tags") or not Path(template.get("cover_path") or "").is_file()):
        raise ValueError(tr("Check the cover and tags in bilibili/upload_template.json.",
                            "请检查 bilibili/upload_template.json 中的封面和标签。"))
    merged = folder / "clips_all.mp4"
    if not folder.exists():
        plan = _prepare(source, folder, fingerprint, mode=mode, manual_input=manual_input,
                        account_paths=account_paths, **options)
    elif (plan.get("source_sha256") == fingerprint and merged.is_file()
          and plan.get("sha256") == _sha256(merged)):
        print(tr("[INFO] Verified the existing edit.", "[提示] 已核验并复用已有成片。"))
    else:
        raise ValueError(tr(f"The output folder is incomplete. Check it before continuing: {folder}",
                            f"输出目录中的文件不完整，请检查后再继续。 {folder}"))
    if source.stat().st_mtime_ns != stat.st_mtime_ns or source.stat().st_size != stat.st_size:
        raise ValueError(tr("The recording is still in progress. Select it again when recording has finished.",
                            "录像仍在录制，请在录制完成后重新选择。"))
    print(tr(f"[OK] Edited video: {merged}", f"[成功] 成片已保存到 {merged}"))
    if on_output:
        on_output(merged)
    if upload is None:
        return 0
    job = LocalSubmission(folder, plan, interactive=account_paths is None, title=template.get("title"))
    if not job.ready():
        # 只有通过 CID 找回了本次投稿的回执才能补加，不能仅凭同名同长度判断。
        recovered = _read(job.receipt)
        if recovered.get("cid"):
            add_replay(template, job.credential, job.title, recovered, recovered["cid"])
        return 0
    return upload(merged, template, replay_start_time=plan["start_time"], local_job=job)
