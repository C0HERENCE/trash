"""一键菜单的本地视频入口，独立于 B 站直播回放下载流程。"""
from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import datetime
from pathlib import Path

import requests
from bilibili_api import sync

from bilibili import bili_login
from bilibili.bili_auth import cookie_str_from_credential, load_credential
from bilibili.replay_section import add_replay
from g4p_accounts import list_account_paths, make_account_path
from g4p_battles import g4p_login, login_flow
from game_for_peace.account import get_account_manager
from game_for_peace.gp_client import GpRequestClient
from local_media import align_events, inspect_recording, match_by_intervals, render
from main import _collect_recent_battles, _extract_wonderful_info


def choose_video():
    try:
        from tkinter import filedialog
    except ImportError:
        return input("请输入本地视频路径（回车取消）：").strip().strip('"')
    return filedialog.askopenfilename(
        title="选择本地游戏录像（将自动剪辑并投稿 B 站）",
        filetypes=[("视频文件", "*.mp4 *.mkv *.flv *.mov *.ts *.m4v"), ("所有文件", "*.*")])


def _camp_client(path):
    try:
        return g4p_login(account_path=path)
    except RuntimeError as exc:
        if str(exc) != "role list missing":
            raise
        print(f"[INFO] {path.name} 的营地登录失效，请使用对应账号扫码。")
        account = get_account_manager(path=path)
        login_flow(GpRequestClient(account), account)
        return g4p_login(account_path=path)


def _survival(battle):
    fields = str(battle.get("survivalTime", "")).split(":")
    if len(fields) not in (2, 3) or not all(x.isdigit() for x in fields):
        return 3600
    return sum(int(x) * 60 ** i for i, x in enumerate(reversed(fields)))


def camp_matches(rec):
    end = rec.start + rec.duration
    candidates = {}
    for path in list_account_paths() or [make_account_path("1")]:
        client = _camp_client(path)
        for role in client.account_manager.role_list:
            client.account_manager.game_open_id = role["openid"]
            for battle in _collect_recent_battles(client, end + 10, role["roleId"]):
                key = (str(role["roleId"]), str(battle["battleId"]))
                candidates[key] = (client, role, battle)

    details = {}

    def detail(key):
        if key in details:
            return details[key]
        client, role, battle = candidates[key]
        # 同一账号的不同区服可能有不同 openid，取回放前必须切回目标角色。
        client.account_manager.game_open_id = role["openid"]
        print(f"[INFO] 核对 {role['roleName']}  {battle.get('playTime')}  "
              f"{battle.get('mapDesc')}  {battle.get('killingCount')} 淘汰")
        info = _extract_wonderful_info(client, battle, role["roleId"])
        if not info:
            raise ValueError("营地未返回该角色的回放事件，请稍后再试。")
        count = str(battle.get("killingCount", ""))
        if count.isdigit() and sum(e["type"] == "淘汰" for e in info["events"]) != int(count):
            raise ValueError("营地战绩与回放淘汰数不一致，请稍后重新选择视频。")
        info.update(role=role["roleName"], battle_id=key[1],
                    result={k: battle.get(k) for k in ("modeDesc", "mapDesc", "teamRank",
                            "survivalTime", "killingCount", "damageAmount", "playTime")})
        details[key] = info
        return info

    if rec.clock in ("文件时间估算", "视频创建时间"):
        # 转存文件的修改时间可能与录制无关。用近期战绩检验画面中的淘汰序列。
        epochs = []
        for key, (_, _, battle) in candidates.items():
            count = str(battle.get("killingCount", ""))
            if count.isdigit() and int(count) >= 5:
                epochs.extend(e["event_ts"].timestamp() for e in detail(key)["events"] if e["type"] == "淘汰")
        match_by_intervals(rec, epochs)
        end = rec.start + rec.duration

    matches = []
    for key, (_, _, battle) in candidates.items():
        start = int(battle["startime"])
        finish = start + _survival(battle)
        if start >= end or finish + 60 < rec.start:
            continue
        info = detail(key)
        if not any(rec.start <= e["event_ts"].timestamp() < end for e in info["events"]):
            continue
        if any(start < prev_end and prev_start < finish and who != key[0]
               for prev_start, prev_end, who, _ in matches):
            raise ValueError("多个营地角色的对局时间重叠，无法确定录像对应的角色。")
        matches.append((start, finish, key[0], info))
    if not matches:
        raise ValueError("录像时段没有可用的击倒或淘汰。请检查营地账号、战绩是否已生成和录像时间。")
    return [m[-1] for m in sorted(matches, key=lambda m: m[0])]


def _time(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    return f"{minutes:02d}:{ms/1000:06.3f}"


def _write_timeline(folder, rec, segments, matches):
    lines = [rec.path.name, f"开录时间 {datetime.fromtimestamp(rec.start):%Y-%m-%d %H:%M:%S}（{rec.clock}）",
             f"原片 {_time(rec.duration)}   成片 {_time(sum(s['duration'] for s in segments))}   共 {len(segments)} 段",
             "", "淘汰时间对照（画面表示计数变化帧，营地表示按对局时间估算）",
             "序号  原片       成片       营地时间            片段  定位  武器及对手"]
    kills, downs = 0, 0
    for n, seg in enumerate(segments, 1):
        for e in seg["events"]:
            if e["type"] == "击倒":
                downs += 1
                continue
            kills += 1
            original = e.get("hud_time", e["event_ts"].timestamp() - rec.start)
            edited = seg["edited_start"] + original - seg["start"]
            method = "画面" if "hud_time" in e else "营地"
            target = "人机" if e.get("target_is_ai") else e.get("target") or "未知"
            lines.append(f"{kills:02d}    {_time(original)}  {_time(edited)}  "
                         f"{e['event_ts']:%m-%d %H:%M:%S}      {n:02d}    {method}  "
                         f"{e.get('weapon') or '未知武器'}  {target}")
    lines.insert(3, f"{len(matches)} 局   {kills} 次淘汰   {downs} 次击倒")
    lines += ["", "片段  成片起点   原片区间                   文件"]
    for n, seg in enumerate(segments, 1):
        lines.append(f"{n:02d}    {_time(seg['edited_start'])}  {_time(seg['start'])} - "
                     f"{_time(seg['end'])}      {seg['file']}")
    (folder / "淘汰时间对照.txt").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    print(f"[OK] {len(matches)} 局，{kills} 次淘汰，{downs} 次击倒。")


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


def _output_folder(source, fingerprint):
    folder = source.with_suffix("")
    if not folder.exists():
        return folder
    receipt = _read(folder / "bilibili_receipt.json")
    known = _read(folder / "local_plan.json").get("source_sha256") or receipt.get("source_sha256")
    if known == fingerprint:
        return folder
    if not known and receipt.get("bvid"):
        # 旧回执没有原片哈希。通过首段的绝对时间和相对切点核实场次，
        # 不能仅凭录制工具每天重复使用的文件名跳过新一局。
        segments = _read(folder / "check" / "plan.json").get("segments", [])
        if segments:
            first = segments[0]
            recorded = int(first["file"].split("_")[1]) - first["start"]
            if abs(inspect_recording(source).start - recorded) < 2:
                return folder
    return source.with_name(f"{source.stem}_{fingerprint[:10]}")


def _prepare(source, folder, fingerprint):
    rec = inspect_recording(source)
    print(f"[INFO] {rec.clock}，{datetime.fromtimestamp(rec.start):%Y-%m-%d %H:%M:%S} 开始，"
          f"时长 {_time(rec.duration)}。")
    matches = camp_matches(rec)
    segments = align_events(rec, matches)
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".local_cut_") as temp:
        work = Path(temp) / "result"
        work.mkdir()
        merged = render(rec, segments, work)
        _write_timeline(work, rec, segments, matches)
        _write(work / "camp_events.json", matches)
        plan = dict(source=source.name, source_sha256=fingerprint, start_time=rec.start, clock=rec.clock,
                    duration=round(sum(s["duration"] for s in segments), 6),
                    segments=segments, sha256=_sha256(merged))
        _write(work / "local_plan.json", plan)
        for name in ("audio.ffgraph", "input.ffconcat"):
            (work / name).unlink(missing_ok=True)
        # 最后统一移交这一轮的输出，避免残留旧片段参加合并。
        work.rename(folder)
    return plan


def _credential():
    cred = load_credential()
    if cred and cred.bili_jct and sync(cred.check_valid()):
        return cred
    if bili_login.main() != 0:
        raise ValueError("B 站登录失败，成片已保留。重新选择同一视频可继续上传。")
    cred = load_credential()
    if not cred or not cred.bili_jct:
        raise ValueError("未取得 B 站投稿凭据。")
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
        raise ValueError("无法核对 B 站投稿记录，已保留成片，请稍后重试。")
    return [item for item in payload["data"]["arc_audits"] if item["Archive"]["title"] == title]


class LocalSubmission:
    """只保护本地任务。分块传输失败可换线，一旦提交稿件则先核对回执。"""

    def __init__(self, folder, plan):
        self.credential = _credential()
        self.plan = plan
        self.title = f"回放 {datetime.fromtimestamp(plan['start_time']):%Y年%m月%d日}"
        self.receipt = folder / "bilibili_receipt.json"
        self.pending = folder / "submit_pending.json"

    def ready(self):
        rows = _archives(self.credential, self.title)
        if self.pending.exists():
            cid = _read(self.pending).get("cid")
            for item in rows:
                if cid and str(cid) in {str(c) for c in (item.get("cid_list") or [])}:
                    self.save(item["Archive"])
                    return False
            raise ValueError("上次已发起提交，尚未查到回执。请核对创作中心，避免重复投稿。")
        for item in rows:
            archive = item["Archive"]
            if abs(int(archive.get("duration") or 0) - self.plan["duration"]) <= 1:
                print(f"[WARN] 创作中心已有同名、时长相近的稿件，已跳过投稿："
                      f"https://www.bilibili.com/video/{archive['bvid']}/")
                return False
        return True

    def before_submit(self, data):
        # 只记录稿件 CID，不把凭据或完整请求写入本地文件。
        cid = data[0]["videos"][0]["cid"]
        with self.pending.open("x", encoding="utf-8") as f:
            json.dump({"cid": cid, "title": self.title}, f, ensure_ascii=False)

    def save(self, result):
        if not isinstance(result, dict) or not result.get("bvid") or not result.get("aid"):
            raise ValueError("B 站没有返回完整稿件号，请核对创作中心。")
        url = f"https://www.bilibili.com/video/{result['bvid']}/"
        _write(self.receipt, dict(title=self.title, url=url, bvid=result["bvid"], aid=result["aid"],
                                 cid=_read(self.pending).get("cid"), file="clips_all.mp4",
                                 source_sha256=self.plan["source_sha256"], sha256=self.plan["sha256"],
                                 submitted_at=datetime.now().astimezone().isoformat(timespec="seconds")))
        self.pending.unlink(missing_ok=True)
        print(f"[OK] B 站已收稿：{url}")


def run(source, template, upload):
    source = Path(source).resolve(strict=True)
    if not source.is_file():
        raise ValueError("请选择一个视频文件。")
    if (source.name == "clips_all.mp4" or source.name.startswith("clip_")) and (
            (source.parent / "local_plan.json").exists() or (source.parent / "bilibili_receipt.json").exists()):
        raise ValueError("当前目录是剪辑结果，请选择原始录像。")
    stat = source.stat()
    print(f"[INFO] 本地视频：{source}")
    fingerprint = _sha256(source)
    folder = _output_folder(source, fingerprint)
    plan = _read(folder / "local_plan.json")
    receipt = _read(folder / "bilibili_receipt.json")
    if receipt.get("bvid"):
        print(f"[INFO] 该录像已投稿，跳过重复上传：https://www.bilibili.com/video/{receipt['bvid']}/")
        return 0
    if not template.get("tags") or not Path(template.get("cover_path") or "").is_file():
        raise ValueError("请检查 bilibili/upload_template.json 中的封面和标签。")
    merged = folder / "clips_all.mp4"
    if not folder.exists():
        plan = _prepare(source, folder, fingerprint)
    elif (plan.get("source_sha256") == fingerprint and merged.is_file()
          and plan.get("sha256") == _sha256(merged)):
        print("[INFO] 成片校验通过，继续上次未完成的投稿。")
    else:
        raise ValueError(f"输出目录存在但内容不完整，为避免覆盖，请先检查 {folder}")
    if source.stat().st_mtime_ns != stat.st_mtime_ns or source.stat().st_size != stat.st_size:
        raise ValueError("录像仍在写入，已停止投稿。请在录制结束后重新选择。")
    print(f"[OK] 成片：{merged}")
    job = LocalSubmission(folder, plan)
    if not job.ready():
        # 只有通过 CID 找回了本次投稿的回执才能补加，不能仅凭同名同长度判断。
        recovered = _read(job.receipt)
        if recovered.get("cid"):
            add_replay(template, job.credential, job.title, recovered, recovered["cid"])
        return 0
    return upload(merged, template, replay_start_time=plan["start_time"], local_job=job)
