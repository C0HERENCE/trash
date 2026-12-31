import time
from datetime import datetime, timedelta

import requests

from clip_labels import EVENT_LABELS, camp_label, weapon_label
from game_for_peace.area_utils import locate_point_with_direction
from ui_language import tr

REQUEST_TIMEOUT = (10, 30)
REQUEST_RETRIES = 20
RETRY_DELAY_SECONDS = 2
SESSION = requests.Session()


def _load_replay_json(data_url, timeout=REQUEST_TIMEOUT, retries=REQUEST_RETRIES):
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            r = SESSION.get(data_url, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt == retries:
                break
            print(tr(f"[WARN] Replay details request failed on attempt {attempt}/{retries}. Retrying in {RETRY_DELAY_SECONDS}s. {exc}",
                     f"[警告] 获取回放详情失败（{attempt}/{retries}），{RETRY_DELAY_SECONDS} 秒后重试。{exc}"))
            time.sleep(RETRY_DELAY_SECONDS)
    raise RuntimeError(tr(f"Could not get replay details: {last_exc}", f"无法获取回放详情。{last_exc}"))


def _camp_uid(value):
    if type(value) not in (int, str):
        return None
    uid = str(value).strip()
    return uid if uid.lower() not in ("", "0", "-1", "null", "none") else None


def _camp_opponents(hero, players, ai_players, dogs):
    """只接受本局能明确归类的对手。战犬、重复或冲突的编号都不参与剪辑。"""
    hero_uid = _camp_uid(hero.get("uid"))
    team = _camp_uid(hero.get("teamid"))
    targets = {_camp_uid(d.get("objid")): None for d in dogs}
    for is_ai, roster in ((False, players), (True, ai_players)):
        for player in roster:
            uid = _camp_uid(player.get("uid"))
            if not uid or uid == hero_uid:
                continue
            if uid in targets or (team and team == _camp_uid(player.get("teamid"))):
                targets[uid] = None
            else:
                targets[uid] = (None if is_ai else player.get("name"), is_ai)
    return targets


def get_wonderful_times(game_open_id, data_url, areas=None, resources=None, mode=None, play_time=None,
                        rank=None, *, settings=None, team=False, precise=False, archive=None):
    data = _load_replay_json(data_url) if archive is None else archive["replay"]
    players = data.get("players") or data.get("basePlayerInfos") or []
    ai_players = data.get("aiPlayers") or []
    if archive and archive.get("hero_uid"):
        hero = next((p for p in players if _camp_uid(p.get("uid")) == archive["hero_uid"]), None)
    else:
        hero = game_open_id and next((p for p in players if p.get("openid") == game_open_id), None)
    if not hero:
        return {}

    start_ts = int(data.get("base", {}).get("startTime", 0))
    start = datetime.fromtimestamp(start_ts)

    hero_uid = _camp_uid(hero.get("uid"))
    if not hero_uid or any(_camp_uid(p.get("uid")) == hero_uid for p in ai_players):
        return {}
    if archive is not None:
        archive["hero_uid"] = hero_uid
    targets = _camp_opponents(hero, players, ai_players, data.get("tickWarDog") or [])

    def event_target(item):
        if _camp_uid(item.get("uid")) != hero_uid:
            return None
        return targets.get(_camp_uid(item.get("tid")))

    total_players = len(players) + len(ai_players)
    ai_count = len(ai_players)

    resources = resources or {}
    hits = []
    for key, kind in (("beats", "击倒"), ("kills", "淘汰")):
        for index, item in enumerate(data.get(key) or []):
            target = event_target(item)
            if target is None:
                continue
            if settings is None and not precise:
                offset = _safe_int(item.get("time"))
            else:
                # 手动校准和 epic shots 都需要原始精度，普通自动匹配仍沿用整秒。
                try:
                    offset = float(item.get("time"))
                except (TypeError, ValueError, OverflowError):
                    continue
                if not 0 <= offset < 86400 or not start_ts:
                    continue
            src = item.get("src") or {}
            locate = ""
            if areas and "x" in src and "y" in src:
                locate = locate_point_with_direction((float(src["x"]), float(src["y"])), areas)
            event = dict(type=kind, offset=offset, event_ts=start + timedelta(seconds=offset) if start_ts else None,
                         weapon=(resources.get(str(item.get("resid"))) or {}).get("name"),
                         target=target[0], target_is_ai=target[1], locate=locate)
            if archive is not None:
                event["event_id"] = f"{key}/{index}"
            hits.append((event, item))

    if settings is not None:
        from super_highlights import enrich_events
        events = enrich_events(data, start, hero, targets, resources, hits, settings, team)
    else:
        events = sorted((event for event, _ in hits), key=lambda x: x["offset"])

    info = {
        "start_time": start_ts,
        "start_time_text": play_time,
        "map": mode,
        "rank": rank,
        "total_players": total_players,
        "ai_count": ai_count,
        "events": events,
    }
    if settings is not None:
        info["team"] = team
    return info

def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _format_mmss(seconds: int) -> str:
    minutes = max(0, seconds) // 60
    secs = max(0, seconds) % 60
    return f"{minutes:02d}:{secs:02d}"


def highlight_info_to_description(info: dict) -> str:
    if not info:
        return ""
    header = (f"{info.get('start_time_text')} | Rank {info.get('rank')} | {camp_label(info.get('map'))} | "
              f"Players {info.get('total_players')} ({info.get('ai_count')} bots)")
    lines = [header]

    last_time_token = None
    for e in info.get("events", []):
        group_token = e.get("label_time")
        show_time = e.get("label_show_time", True)
        time_token = group_token if show_time else ""
        locate = e.get("locate") or ""
        prefix = f"{time_token} {locate}".strip() if time_token else ""
        label = (
            f"{prefix} {weapon_label(e.get('weapon'))} "
            f"{EVENT_LABELS.get(e.get('type'), e.get('type'))} '"
            f"{'bot' if e.get('target_is_ai') else e.get('target')}'"
        ).strip()
        if e.get("reasons"):
            label = " ".join(filter(None, (prefix, e.get("weapon"), e["type"], e.get("target"),
                                           " / ".join(e["reasons"]))))
        if group_token and group_token == last_time_token and lines:
            lines[-1] = f"{lines[-1]}, {label}"
        else:
            lines.append(label)
        if group_token:
            last_time_token = group_token

    desc = "\n".join(lines)
    return desc

def _split_description(text: str, max_chars: int = 1000) -> list[str]:
    if not text:
        return []
    lines = text.splitlines()
    chunks = []
    current_lines = []
    current_len = 0
    for line in lines:
        extra = len(line) + (1 if current_lines else 0)
        if current_lines and current_len + extra > max_chars:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_len = 0
        if not current_lines and len(line) > max_chars:
            chunks.append(line)
            continue
        current_lines.append(line)
        current_len += extra
    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks

def preprocess_wonderful(
    wonderful_times,
    start_time,
    end_time,
    pad_before=15,
    pad_after=6,
    label_advance=10,
    *,
    include_events=False,
):
    start_dt = datetime.fromtimestamp(start_time)
    total_len = max(0, end_time - start_time)

    # sort matches by start time
    match_infos = sorted(
        [i for i in wonderful_times if i],
        key=lambda x: x.get("start_time", 0),
    )

    intervals = []
    for info in match_infos:
        if len(info.get("events", [])) == 0:
            continue
        for event in info.get("events", []):
            event_ts = event.get("event_ts")
            if not isinstance(event_ts, datetime):
                continue
            off = (event_ts - start_dt).total_seconds()
            if off < 0 or off > total_len:
                continue
            # 可调的前后余量不能把断播另一侧的画面拼进来。
            left, right = event.get("stream_bounds", (0, total_len))
            s = max(left, off - event.get("pad_before", pad_before))
            e = min(right, off + event.get("pad_after", pad_after))
            if e > s:
                intervals.append({"start": s, "end": e, "event": event})

    if not intervals:
        return [], []

    intervals.sort(key=lambda x: (x["start"], x["end"]))
    segments = []
    for item in intervals:
        s, e = item["start"], item["end"]
        if not segments:
            segments.append({"start": s, "end": e, "events": [item["event"]]})
            continue
        last = segments[-1]
        if s <= last["end"]:
            last["end"] = max(last["end"], e)
            last["events"].append(item["event"])
        else:
            segments.append({"start": s, "end": e, "events": [item["event"]]})

    concat_cursor = 0.0
    included_events = set()
    for seg in segments:
        seg_duration = max(0.0, seg["end"] - seg["start"])
        label_offset = max(0, seg["events"][0].get("pad_before", pad_before) - label_advance)
        label_ts = concat_cursor + label_offset
        label_time = _format_mmss(int(label_ts))
        for idx, event in enumerate(seg["events"]):
            event["label_ts"] = label_ts
            event["label_time"] = label_time
            event["label_show_time"] = idx == 0
            included_events.add(id(event))
        concat_cursor += seg_duration

    for info in match_infos:
        info["events"] = [e for e in info.get("events", []) if id(e) in included_events]

    descriptions = [highlight_info_to_description(info) for info in match_infos if info["events"]]
    description = "\n".join([d for d in descriptions if d])
    description_chunks = _split_description(description, max_chars=1000)

    if include_events:
        return segments, description_chunks
    clips = [(round(seg["start"], 3), round(seg["end"] - seg["start"], 3)) for seg in segments]
    return clips, description_chunks
