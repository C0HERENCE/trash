"""B 站回放和本地录像共用的剪辑模式、片段命名和时间对照表。"""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from ui_language import tr

BEFORE, AFTER = 12, 5



@dataclass(frozen=True)
class ClipTiming:
    human: tuple[int, int]
    bot: tuple[int, int]

    def apply(self, events):
        for event in events:
            before, after = self.bot if event.get("target_is_ai") is True else self.human
            event.update(pad_before=before, pad_after=after)

    def suffix(self, mode):
        # Keep existing plans and upload receipts usable for the original durations.
        pairs = [self.human] if mode == "human" else [self.human, self.bot]
        if mode == "super" or all(pair == (BEFORE, AFTER) for pair in pairs):
            return ""
        return "_timing_" + "_".join(f"{a}-{b}" for a, b in pairs)


CLIP_MODES = {"human": "Human players only", "all": "All (human players and bots)",
              "super": "epic shots"}
REPLAY_SUFFIXES = {"human": "_human_only", "all": "_all"}
LEGACY_REPLAY_SUFFIXES = {"human": "_只剪活人", "all": "_都剪辑"}
EVENT_LABELS = {"击倒": "Knockdown", "淘汰": "Elimination"}
CLOCK_LABELS = {
    "直播内嵌时间": "Embedded stream timestamps",
    "录制时间索引": "Recording time index",
    "文件名时间": "Recording filename",
    "视频创建时间": "Video creation time",
    "录制文件起止时间": "Recording file timestamps",
    "文件时间估算": "Estimated file time",
    "画面淘汰间隔": "On-screen elimination intervals",
    "手动校准": "Manual calibration",
    "直播回放时间": "Bilibili replay timestamps",
}
CAMP_LABELS = {
    "排位": "Ranked", "创意": "Creative", "经典": "Classic", "娱乐": "Arcade",
    "第一人称": "First person", "第三人称": "Third person",
    "经典四排": "Classic squads", "排位四排": "Ranked squads",
    "海岛": "Island", "度假岛": "Resort Island", "超体对抗": "Superpower Showdown",
    "冰雪新疆": "Snowy Xinjiang", "冰雪新疆:阿勒泰": "Snowy Xinjiang - Altay",
    "沙漠": "Desert", "雨林": "Rainforest", "雪地": "Snowfield", "山谷": "Valley",
}
WEAPON_LABELS = {
    "突击步枪": "Assault rifle", "射手步枪": "Marksman rifle", "冲锋枪": "SMG",
    "霰弹枪": "Shotgun", "狙击枪": "Sniper rifle", "轻机枪": "Light machine gun",
    "手枪": "Pistol", "十字弩": "Crossbow", "平底锅": "Frying pan",
    "破片手榴弹": "Frag grenade", "燃烧瓶": "Molotov cocktail",
}


def camp_label(value):
    return " / ".join(CAMP_LABELS.get(part, part) for part in (value or "Unknown").split("·"))


def weapon_label(value):
    if not value:
        return "Unknown weapon"
    for suffix, label in WEAPON_LABELS.items():
        if value.endswith(suffix):
            model = value.removesuffix(suffix).strip()
            return f"{model} {label}" if model else label
    return value


def target_label(event):
    if event.get("mixed"):
        return "Mixed"
    if event.get("target_is_ai") is True:
        return "Bot"
    if event.get("target_is_ai") is False:
        return "Human"
    return "Action" if event.get("reasons") else "Unknown"


def clip_filename(start, duration, events):
    labels = {target_label(e) for e in events}
    label = next(iter(labels)) if len(labels) == 1 else "Mixed"
    return f"clip_{int(start)}_{round(duration)}_{label.lower()}.mp4"


def format_time(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    return f"{minutes:02d}:{ms/1000:06.3f}"


def write_timeline(folder, segments, *, title, start, duration, clock, match_count, mode, replay=False):
    counts = Counter((target_label(e), e["type"]) for seg in segments for e in seg["events"])
    summary = "   ".join(f"{label} (knockdowns {counts[label, '击倒']}, eliminations {counts[label, '淘汰']})"
                         for label in ("Human", "Bot"))
    if mode == "super":
        summary = f"Selected events {sum(counts.values())}   {summary}"
    note = ("Edited times use Camp events and planned cuts. Keyframes and stream gaps may affect timing." if replay
            else "HUD uses the on-screen counter. Camp uses the recorded match time.")
    lines = [title, f"Mode | {CLIP_MODES[mode]}",
             f"Start | {datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S} ({CLOCK_LABELS.get(clock, clock)})",
             f"Original {format_time(duration)}   Edited {format_time(sum(s['duration'] for s in segments))}   Clips {len(segments)}",
             f"Matches {match_count}   {summary}",
             "", "入选事件与命中理由" if mode == "super" else "Knockdowns and eliminations", note,
             "No.   Original    Edited      Camp time       Clip  Source  Event        Target  Weapon and opponent"
             + ("  | 玩法与命中条件" if mode == "super" else "")]
    index = 0
    for n, seg in enumerate(segments, 1):
        for e in seg["events"]:
            index += 1
            original = e.get("hud_time", e["event_ts"].timestamp() - start)
            edited = seg["edited_start"] + original - seg["start"]
            method = "HUD" if "hud_time" in e else "Camp"
            lines.append(f"{str(index).zfill(2):<4}  {format_time(original):>10}  {format_time(edited):<10}  "
                         f"{e['event_ts']:%m-%d %H:%M:%S}  {str(n).zfill(2):<4}  {method:<6}  "
                         f"{EVENT_LABELS.get(e['type'], e['type']):<11}  {target_label(e):<6}  {weapon_label(e.get('weapon'))}  "
                         f"{e.get('target') or '-'}" + (("  | 团竞 · " if e.get("team") else "  | 经典 · ")
                                                     + "、".join(e["reasons"]) if e.get("reasons") else "")
                         + ("（死亡后结算，未匹配到复活）" if e.get("delayed") else ""))
    lines += ["", "Clip  Edited      Original range           Filename"]
    for n, seg in enumerate(segments, 1):
        lines.append(f"{str(n).zfill(2):<4}  {format_time(seg['edited_start']):<10}  {format_time(seg['start']):>10} - "
                     f"{format_time(seg['end']):<10}  {seg['file']}")
    path = folder / "highlight_timeline.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    print(tr(f"[OK] Matches {match_count}   {summary}",
             f"[成功] 共 {match_count} 场   入选事件 {sum(counts.values())}   "
             f"真人（击倒 {counts['Human', '击倒']}，淘汰 {counts['Human', '淘汰']}）   "
             f"人机（击倒 {counts['Bot', '击倒']}，淘汰 {counts['Bot', '淘汰']}）"))
    return path
