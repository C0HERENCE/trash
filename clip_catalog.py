"""营地对局存档、片段标签及按可见画面时间生成的投稿时间点。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess

from clip_labels import AFTER, BEFORE
from concat_clips import collect_clips, sort_key
from super_settings import RULES, load_settings, super_suffix
from processing_limits import run_stage
from ui_language import tr

INDEX = "clip_index.json"
DESCRIPTION = "视频简介.txt"
FFPROBE = Path(__file__).resolve().parent / "bin" / "ffprobe.exe"


def _read(path, fallback=None):
    if not path.is_file():
        return fallback
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _save(path, data):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(data)
    temp.replace(path)


def pack_match(archive):
    # 几十局原始坐标展开成 Python 对象会占用大量内存。仅保留紧凑 JSON，
    # 不写登录信息、头像链接、玩家 OpenID 或带临时签名的回放下载地址。
    data = dict(archive["replay"])
    for roster in ("players", "basePlayerInfos", "aiPlayers"):
        if data.get(roster):
            data[roster] = [{k: v for k, v in player.items() if k not in ("openid", "url")}
                            for player in data[roster]]
    return json.dumps({**archive, "replay": data}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _match_path(folder, key):
    if not re.fullmatch(r"[0-9a-zA-Z_-]{1,94}", key):
        key = hashlib.sha256(key.encode()).hexdigest()
    return folder / "camp_matches" / f"match_{key}.json"


def _visible_time(path):
    """与同步拼接一致，忽略 MP4 裁切时隐藏的预滚帧，避免按文件名累计整秒。"""
    result = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                             "stream=time_base:packet=pts,duration,flags", "-of", "json", path],
                            capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    data = json.loads(result.stdout)
    if not data.get("streams"):
        raise ValueError("Missing video stream")
    num, den = map(int, data["streams"][0]["time_base"].split("/"))
    visible = [(p["pts"], p["duration"]) for p in data["packets"]
               if "D" not in p["flags"] and p["pts"] >= 0]
    first = min(t for t, _ in visible)
    return first * num / den, (max(t + d for t, d in visible) - first) * num / den


def _event_time(event):
    stamp = event["event_ts"]
    return (datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp).timestamp()


def _compact_event(event, source, recording_start):
    row = {k: event[k] for k in ("event_id", "battle_id", "type", "target_is_ai", "mixed", "weapon", "team",
                                  "categories", "reasons") if k in event}
    if "hud_time" in event:
        row["time"] = recording_start + event["hud_time"] - source
        row["hud"] = True
    else:
        row["time"] = _event_time(event) - source
    return row


def _signature(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def _tag_matches(folder, index, settings):
    """按整局判断连杀，按事件编号回填，保留同秒的多个目标与 HUD 校准。"""
    from auto_cut import get_wonderful_times
    from super_highlights import select_events
    by_match = defaultdict(list)
    for clip in index["clips"].values():
        clip["events"] = [e for e in clip["events"] if not e.get("additional")]
        for event in clip["events"]:
            if event.get("battle_id"):
                by_match[event["battle_id"]].append((clip, event))
    for key, rows in by_match.items():
        archive = _read(_match_path(folder, key))
        if not archive:
            continue
        team = archive["team"]
        info = get_wonderful_times(None, None, resources=archive["configs"], settings=settings,
                                    team=team, archive=archive)
        if not info:
            continue
        selected = select_events(info["events"], settings, team=team)
        tagged = {e["event_id"]: e for e in selected if e.get("event_id")}
        hits = {e["event_id"]: e for e in info["events"] if e.get("event_id")}
        for clip, event in rows:
            if not event.get("event_id"):
                continue
            match = tagged.get(event["event_id"])
            event["categories"] = match.get("categories", {}) if match else {}
            hit = hits.get(event["event_id"])
            if hit and not event.get("hud"):
                event["time"] = _event_time(hit) - clip["source"]
        # 投掷、载具等额外事件没有击倒/淘汰编号。只标注实际出现在片内的事件。
        for extra in selected:
            if extra.get("event_id") or (index["mode"] == "human" and
                                         (extra.get("target_is_ai") or extra.get("mixed"))):
                continue
            when = _event_time(extra)
            for clip, _ in rows:
                if clip["source"] <= when < clip["source"] + clip["duration"]:
                    clip["events"].append(dict(_compact_event(extra, clip["source"], 0),
                                               battle_id=key, additional=True))
                    break
    index["rules"] = super_suffix(settings)


def save_matches(folder, matches, events):
    """第一段成功落盘时即保存所属对局。后续下载中止也能保留 JSON。"""
    used = {e.get("battle_id") for e in events}
    for match in matches:
        if match.get("_camp") and match["battle_id"] in used:
            path = _match_path(folder, match["battle_id"])
            path.parent.mkdir(exist_ok=True)
            _save(path, match["_camp"])
            match.pop("_camp")


def archive_clips(folder, segments, matches, recording_start, mode="all", *, local=False, previous=None,
                  upload_start=None):
    """只写入已导出片段实际引用的对局。旧目录补全时不丢弃此前的记录。"""
    folder = Path(folder)
    save_matches(folder, matches, (e for seg in segments if (folder / seg["file"]).is_file() for e in seg["events"]))
    index = previous or {"version": 1, "mode": mode, "clips": {}}
    index["recording_start"] = upload_start or recording_start
    def timing(seg):
        path = folder / seg["file"]
        if not local:
            try:
                return _visible_time(path)
            except (OSError, KeyError, ValueError, subprocess.TimeoutExpired):
                print(tr(f"Estimated timing for {path.name}", f"{path.name} 无法读取画面时长，暂用计划时长。"))
        return 0, seg["duration"]

    existing = [seg for seg in segments if (folder / seg["file"]).is_file()]
    for seg, (origin, duration) in zip(existing, run_stage("probe", timing, existing)):
        path = folder / seg["file"]
        start = recording_start + seg["start"]
        index["clips"][path.name] = dict(source=start, duration=duration, origin=origin,
                                         signature=_signature(path), events=[
                                             _compact_event(e, start, recording_start) for e in seg["events"]])
    if mode != "super" and (folder / "camp_matches").is_dir():
        _tag_matches(folder, index, load_settings())
    if not local and "delay" not in index and any(e.get("categories") for row in index["clips"].values()
                                                   for e in row["events"]):
        from replay_clock import calibrate
        calibrate(folder, index)
    _save(folder / INDEX, index)
    return index


def _legacy_local(folder, files):
    plan = _read(folder / "local_plan.json") or _read(folder / "check" / "plan.json", {})
    if not plan:
        return {}
    old = _read(folder / "camp_events.json", [])
    matches = old if isinstance(old, list) else [old]
    segments = {s["file"]: s for s in plan.get("segments", [])}
    rows = {}
    for path in files:
        seg = segments.get(path.name)
        if not seg:
            continue
        start = plan.get("start_time", sort_key(path)[0] - seg["start"])
        source = start + seg["start"]
        events = seg.get("events")
        if events is None:
            events = [e for match in matches for e in match.get("events", [])
                      if e.get("event_ts") and source <= _event_time(e) < source + seg["duration"]]
        rows[path.name] = dict(source=source, duration=seg["duration"], origin=0,
                               events=[dict(_compact_event(e, source, start), stamp=_event_time(e),
                                            target=e.get("target")) for e in events])
    return rows


def _historical_ranges(match, events, base, end, mode):
    """最初的回放算法包含战犬。它可解释两个区间连在一起，但不算真人或人机。"""
    from auto_cut import preprocess_wonderful
    variants = [events]
    if mode == "all" and match.get("_camp"):
        archive = json.loads(match["_camp"])
        raw = archive["replay"]
        dogs = {str(d["objid"]) for d in raw.get("tickWarDog") or [] if d.get("objid")}
        bridges = [dict(type="战犬", event_ts=datetime.fromtimestamp(match["start_time"] + int(float(hit["time"]))),
                        offset=int(float(hit["time"])), bridge=True)
                   for table in ("beats", "kills") for hit in raw.get(table) or []
                   if str(hit.get("uid")) == archive["hero_uid"] and str(hit.get("tid")) in dogs]
        if bridges:
            variants.append(events + bridges)
    seen = set()
    for batch in variants:
        segments, _ = preprocess_wonderful([{**match, "events": batch}], base, end, pad_before=BEFORE,
                                            pad_after=AFTER, include_events=True)
        for seg in segments:
            key = int(base + seg["start"]), int(seg["end"] - seg["start"])
            recorded = [e for e in seg["events"] if not e.get("bridge")]
            if recorded and key not in seen:
                seen.add(key)
                yield key, dict(seg, events=recorded, duration=key[1])


def backfill(folder, account_paths, progress=None):
    """旧版回放要求还原出的起点、长度同时相等。无法验证时保留未知。"""
    from main import _collect_battles_in_windows, _extract_wonderful_info, g4p_login, role_client
    folder = Path(folder)
    files, _ = collect_clips(folder)
    if not files:
        raise ValueError(tr("No clips found.", "没有可补全的片段。"))
    index = _read(folder / INDEX)
    known = (index or {}).get("clips", {})
    needed = [p for p in files if known.get(p.name, {}).get("signature") != _signature(p)]
    if not needed:
        return 0
    lo = sort_key(needed[0])[0]
    hi = sum(sort_key(needed[-1])[:2])
    local = _legacy_local(folder, needed)
    paths = {}
    for path in needed:
        paths.setdefault(sort_key(path)[:2], []).append(path)
    def fetch_account(account):
        client = g4p_login(account_path=account, interactive=False)
        jobs = []
        for role in client.account_manager.role_list:
            client.account_manager.game_open_id = role["openid"]
            battles = _collect_battles_in_windows(client, [(lo - 3600, hi)], role["roleId"], page_count=6)
            jobs.extend((client, role, battle) for battle in battles)
        return jobs

    def fetch_detail(job):
        client, role, battle = job
        try:
            with role_client(client, role) as active:
                return _extract_wonderful_info(active, battle, role["roleId"])
        except InterruptedError:
            raise
        except Exception:
            print(tr("One match was unavailable.", "有一局回放暂不可用。"))
            return None

    unique = {}
    for jobs in run_stage("battle", fetch_account, account_paths):
        for client, role, battle in jobs:
            unique.setdefault((role["roleId"], str(battle["battleId"])), (client, role, battle))
    matches = [info for info in run_stage("battle", fetch_detail, unique.values(), progress=progress)
               if info and info["events"]]
    found = []
    mode = "human" if folder.name.endswith(("_human_only", "_只剪活人")) else "all"
    if local:
        # 本地录像可能向关键帧扩展过，按原计划中每个事件的时间、类型和目标核验。
        lookup = defaultdict(list)
        for match in matches:
            for event in match["events"]:
                lookup[int(_event_time(event)), event["type"], event.get("target_is_ai")].append(event)
        for name, row in local.items():
            events = []
            for old in row["events"]:
                candidates = lookup[int(old["stamp"]), old["type"], old.get("target_is_ai")]
                if len(candidates) > 1 and old.get("target"):
                    candidates = [e for e in candidates if e.get("target") == old["target"]]
                if len(candidates) != 1:
                    break
                hit = dict(candidates[0])
                if old.get("hud"):
                    hit["hud_time"] = row["source"] + old["time"]
                events.append(hit)
            if events and len(events) == len(row["events"]):
                found.append(dict(file=name, start=row["source"], duration=row["duration"], events=events))
        base = 0
    else:
        base = lo - 120
        candidates = defaultdict(list)
        for match in matches:
            events = [e for e in match["events"] if mode == "all" or e["target_is_ai"] is False]
            for key, seg in _historical_ranges(match, events, base, hi + 120, mode):
                candidates[key].append(seg)
        for key, paths_here in paths.items():
            if len(candidates[key]) == len(paths_here) == 1:
                found.append({**candidates[key][0], "file": paths_here[0].name})
    if not found:
        raise ValueError(tr("No exact matches. Check Camp accounts and replay availability.",
                            "没有精确匹配到片段，请检查营地账号和对局回放是否仍可查看。"))
    # base 是重建旧版切点使用的搜索边界，不能拿它当作开播时间。
    original = (index or {}).get("recording_start") or (_read(folder / "local_plan.json", {}) or {}).get("start_time")
    timeline = folder / "highlight_timeline.txt"
    if not original and timeline.is_file():
        date = re.search(r"^Start \| (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)",
                         timeline.read_text(encoding="utf-8-sig", errors="replace"), re.M)
        if date:
            original = datetime.fromisoformat(date[1]).timestamp()
    if not original:
        original = sort_key(files[0])[0]
    archive_clips(folder, found, matches, base, mode, local=bool(local), previous=index, upload_start=original)
    return len(found)


def stamp(seconds):
    hh, rest = divmod(max(0, int(seconds + .000001)), 3600)
    mm, ss = divmod(rest, 60)
    return (f"{hh:02d}:" if hh else "") + f"{mm:02d}:{ss:02d}"


def _target(events, filename):
    types = {e.get("target_is_ai") for e in events if isinstance(e.get("target_is_ai"), bool)}
    if len(types) == 2 or any(e.get("mixed") for e in events):
        return "mixed"
    if types:
        return "bot" if True in types else "human"
    if events and any(e.get("reasons") for e in events):
        return "action"
    suffix = Path(filename).stem.rsplit("_", 1)[-1].lower()
    return {"活人": "human", "人机": "bot", "混合": "mixed", "human": "human",
            "bot": "bot", "mixed": "mixed", "action": "action"}.get(suffix, "unknown")


def _labels(event, english=False):
    from weapon_catalog import weapon_model
    labels = []
    for key, detail in event.get("categories", {}).items():
        if key not in RULES:
            continue
        if english:
            label = RULES[key]["label"]
            if key in ("distance", "streak", "low_hp"):
                number = re.search(r"[\d.]+", detail)
                if number:
                    label += " · " + number[0] + (" m" if key == "distance" else "")
        elif key == "headshot":
            label = "爆头" + event["type"]
        elif key == "distance":
            label = "远距离" + event["type"] + detail.removeprefix("距离")
        elif key in ("multi", "multi_down", "burst"):
            label = RULES[key]["event_name"] + " · " + detail
        elif key == "weapon":
            label = "指定武器"
        elif key == "low_hp":
            label = "残血" + event["type"] + " · " + detail.removeprefix("残血 ")
        else:
            label = detail
        if key == "weapon" and event.get("weapon"):
            label += " · " + weapon_model(event["weapon"])
        labels.append(label)
    if not labels and not english:
        labels.extend(event.get("reasons", []))
    return list(dict.fromkeys(labels))


def catalog(folder, *, movie=None, timing=None, write=False, files=None):
    """每次按实际合并顺序定位事件。每个成片单独记录时间表，续投不串用新版本。"""
    folder = Path(folder)
    if files is None:
        files = collect_clips(folder)[0]
    index = _read(folder / INDEX, {})
    rows = index.get("clips") or {}
    legacy = _legacy_local(folder, files) if len(rows) < len(files) else {}
    if index and index.get("mode") != "super" and (folder / "camp_matches").is_dir():
        settings = load_settings()
        if index.get("rules") != super_suffix(settings):
            _tag_matches(folder, index, settings)
            _save(folder / INDEX, index)
            write = True
    items, lines = [], defaultdict(list)
    cursor = 0.0
    missing = 0
    for number, path in enumerate(files, 1):
        row = rows.get(path.name, {})
        if row.get("signature") and row["signature"] != _signature(path):
            row = {}
        if not index or not row:
            missing += 1
            row = legacy.get(path.name, {})
        events = row.get("events", [])
        origin, duration = row.get("origin", 0), row.get("duration", sort_key(path)[1])
        if timing and path.name in timing:
            origin, duration = timing[path.name]
        elif index and not row:
            try:
                origin, duration = _visible_time(path)
            except (OSError, KeyError, ValueError, subprocess.TimeoutExpired):
                pass
        moments, details = [], []
        for event in sorted(events, key=lambda e: e["time"]):
            labels = _labels(event)
            aligned = event.get("observed", event["time"] + (0 if event.get("hud") else index.get("delay", 0)))
            at = max(0, min(duration - .001, aligned - origin))
            point = stamp(cursor + at)
            target = _target([event], "")
            who = {"human": tr("Human", "真人"), "bot": tr("Bot", "人机"),
                   "mixed": tr("Human + bot", "真人和人机")}.get(target, "")
            action = tr({"淘汰": "Kill", "击倒": "Knockdown"}.get(event["type"], event["type"]), event["type"])
            details.append("  ".join(filter(None, (stamp(at), who, action, event.get("weapon")))))
            if not labels:
                continue
            lines[point].append("、".join(labels))
            translated = tr(_labels(event, english=True), labels) or labels
            moments.append({"at": point, "tags": translated})
        items.append(dict(number=number, path=str(path.resolve()), name=path.name,
                          target=_target(events, path.name), duration=stamp(round(duration)),
                          start=stamp(cursor), moments=moments, details="\n".join(details),
                          clock=datetime.fromtimestamp(sort_key(path)[0]).strftime("%H:%M:%S")))
        cursor += duration
    description = ""
    if lines:
        description = "超级精彩击杀\n" + "\n".join(
            f"{point}  {' / '.join(values)}" for point, values in lines.items())
    if write:
        note = folder / DESCRIPTION
        # 手工撰写的同名简介不覆盖。规则变化后不能残留上一版的时间点。
        if not note.exists() or note.read_text(encoding="utf-8-sig", errors="replace").startswith("超级精彩击杀\n"):
            if description or note.exists():
                _save(note, ((description or "超级精彩击杀\n当前筛选条件下没有匹配的事件。") + "\n").encode("utf-8-sig"))
    if movie and index:
        _save(movie.with_suffix(".timeline.json"), dict(signature=_signature(movie), description=description,
                                                        start=index.get("recording_start")))
    return dict(clips=items, missing=missing, description=description, duration=round(cursor, 6),
                highlights=sum(bool(item["moments"]) for item in items),
                events=sum(map(len, lines.values())))


def movie_metadata(movie):
    """只在成片与生成时的文件一致时附加时间点，普通外部视频不带片段标签。"""
    path = Path(movie)
    if not re.fullmatch(r"clips_all(?:_\d+)?\.mp4", path.name):
        return {}
    record = _read(path.with_suffix(".timeline.json"))
    if record and record.get("signature") == _signature(path):
        return record
    return {}


def movie_description(movie):
    return movie_metadata(movie).get("description", "")
