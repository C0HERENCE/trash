"""本地视频、直播回放和两个设置界面共用一份规则与参数定义。"""
import hashlib
import json
from pathlib import Path

from super_dialog_zh import FIELD_LABELS
from weapon_catalog import weapon_tokens

SETTINGS_PATH = Path(__file__).with_name("super_settings.json")


class SettingsError(ValueError):
    """默认保留英文报错，中文界面可直接读取 zh。"""

    def __init__(self, message, zh):
        super().__init__(message)
        self.zh = zh


def _number(label, default, minimum=1, maximum=120):
    return dict(label=label, type="number", min=minimum, max=maximum, step=1, default=default)


FIELDS = {
    "before": _number("Before (s)", 12, 0),
    "after": _number("After (s)", 5, 0),
    "multi_seconds": _number("Within (s)", 15),
    "multi_count": _number("Kills", 3, 2, 50),
    "down_seconds": _number("Within (s)", 10),
    "down_count": _number("Knocks", 2, 2, 50),
    "streak_count": _number("Kills in one life", 5, 2, 100),
    "health": _number("Max HP", 20, 1, 999),
    "distance": dict(label="Min distance (m)", type="number", min=0.01, max=10000, step=0.01, default=100),
    "weapons": dict(label="Weapon models", type="text", default="M24, AWM"),
    "counter_seconds": _number("After hit (s)", 5),
    "revenge_seconds": _number("After death (s)", 30, 1, 600),
    "remaining": _number("Max players left", 10, 1, 100),
    "damage_seconds": _number("Within (s)", 5),
    "damage": _number("Min damage", 150, 1, 10000),
    "hurt": _number("Min damage per hit", 70, 1, 1000),
    "throw_count": _number("Min enemies", 1, 1, 100),
    "skill_names": dict(label="Action keywords", type="text", default="背负, 冲浪"),
    "items": dict(label="Item names", type="text", default="头盔(3级), 防弹衣(3级)"),
}


def _rule(key, event_name, label, hint="", *fields):
    # 界面选项与剪辑记录分开命名，保留旧记录中的事件和命中理由。
    return dict(key=key, event_name=event_name, label=label, hint=hint, fields=list(fields))


GROUPS = [
    dict(title="Combat", rules=[
        _rule("headshot", "爆头", "Headshots",
              "Includes headshot knockdowns. Direct headshot kills count against the last squad member in Classic and any opponent in Team Deathmatch. Finishing a downed enemy is excluded."),
        dict(_rule("parachute_hit", "击倒或淘汰跳伞中的敌人", "Hit a parachuting enemy",
                   "Knock down or eliminate an enemy in free fall or under a parachute. An airborne knockdown counts even if the kill comes after landing."), classic_only=True),
        _rule("vehicle_hit", "击倒或淘汰载具上的敌人", "Enemy in a vehicle",
              "Knock down or eliminate a driver or passenger. The instant they exit counts. Later hits are excluded."),
        _rule("own_vehicle_hit", "本人在载具上击倒或淘汰敌人", "Attack from a vehicle",
              "Knock down or eliminate an enemy while driving or riding. Kills after you exit are excluded."),
        _rule("vehicle_ram", "本人驾驶载具撞倒或撞死敌人", "Run over an enemy",
              "Knock down or eliminate an enemy by hitting them with a vehicle you drive. Gunfire, explosions and damage alone do not count."),
        _rule("multi", "快速多杀", "Multi-kill", "Keep the entire group of kills in one life.", "multi_seconds", "multi_count"),
        _rule("multi_down", "连续击倒", "Quick knockdowns", "Keep the entire group of knockdowns in one life.", "down_seconds", "down_count"),
        _rule("streak", "不死连杀", "Kill streak", "Start with the kill that reaches the threshold. Death or respawn resets the streak.", "streak_count"),
        _rule("ace", "团灭标记", "Squad wipe", "Camp marked this kill as a squad wipe. Your teammates may have made the other kills."),
        _rule("wonderful", "营地精彩标记", "Camp highlight", "Keep your knockdown or kill against the marked opponent."),
        _rule("leader", "营地最高击杀者标记", "Camp kill leader", "Keep your kill at the time of the kill leader marker."),
        _rule("weapon", "指定武器击倒或淘汰", "Selected weapons", "Choose or enter models for knockdowns and kills. M24 and M249 match separately.", "weapons"),
        _rule("distance", "远距离击倒或淘汰", "Long range", "Knock down or eliminate an enemy at or beyond this 3D distance.", "distance"),
    ]),
    dict(title="Damage and counters", rules=[
        _rule("low_hp", "残血击倒或淘汰", "Low HP", "Knock down or eliminate an enemy at low HP. Uses the latest HP reading in the previous 3 seconds.", "health"),
        _rule("counter", "受击反打", "Counterattack", "Knock down or eliminate the opponent who just damaged you.", "counter_seconds"),
        _rule("revenge", "复仇", "Revenge", "Eliminate the opponent who last killed you.", "revenge_seconds"),
        dict(_rule("closing", "残局击倒或淘汰", "Late game", "Knock down or eliminate an enemy when few players remain. Uses the latest Camp player count.", "remaining"), classic_only=True),
        _rule("burst", "短时间高伤害", "Burst damage", "Keep the hits that reach the damage threshold within the time limit.", "damage_seconds", "damage"),
        _rule("hurt", "受到高伤害", "Heavy hit taken", "Take this much damage or more from a single enemy hit.", "hurt"),
        _rule("throw", "投掷物影响对手", "Throwable hits", "Count distinct enemies affected. Use the time of impact when available.", "throw_count"),
        _rule("vehicle", "击毁载具", "Destroy a vehicle", "Shoot a vehicle and reduce its durability to zero."),
        _rule("skill_damage", "超体技能伤害", "Ability damage", "Deal damage to an enemy with a Superpower Showdown ability."),
    ]),
    dict(title="Support and recovery", rules=[
        _rule("assist", "助攻", "Assist", "Use the assist time recorded by Camp."),
        _rule("finish", "协助补枪", "Finish a teammate's knockdown", "Finish an enemy your teammate knocked down. The assist, damage and kill records must agree."),
        _rule("rescue", "救起队友", "Revive a teammate", "You complete the revive."),
        _rule("saved", "被队友救起", "Get revived by a teammate", "Your teammate completes the revive."),
        _rule("self_rescue", "疑似自救", "Possible self-revive", "Camp lists you as both the rescuer and the player revived."),
        _rule("knocked", "被击倒", "Get knocked down", "Apply opponent filters to the player who knocked you down."),
        _rule("death", "被淘汰", "Get eliminated", "Apply opponent filters to the player who eliminated you."),
        _rule("revive", "淘汰后复活", "Respawn after death", "Exclude the initial spawn and respawns without a recorded death."),
    ]),
    dict(title="Player actions", rules=[
        _rule("cast", "超体技能施放", "Use a Superpower Showdown ability"),
        _rule("skill", "指定技能或动作", "Ability or action", "Enter comma-separated keywords from Camp. Any match in the action name counts.", "skill_names"),
        _rule("pickup", "拾取指定物品", "Pick up items", "Enter comma-separated item names from Camp. A partial match counts.", "items"),
        _rule("drive", "上下载具", "Enter or exit a vehicle"),
        _rule("parachute", "跳伞阶段变化", "Parachuting phase changes"),
        _rule("reload", "换弹状态变化", "Reload state changes"),
        _rule("sign", "快捷标记与回应", "Quick markers and replies"),
        _rule("dance", "表情与舞蹈", "Emotes and dances"),
    ]),
]
RULES = {r["key"]: r for group in GROUPS for r in group["rules"]}
MODES = {"classic": "Classic", "team": "Team Deathmatch"}
_MODES_ZH = {"classic": "经典", "team": "团队竞技"}
DEFAULTS = {
    key: dict(enabled=True, human_only=True,
              rules=["headshot", "multi", "ace", "wonderful", "low_hp", "throw", "vehicle"],
              **{name: field["default"] for name, field in FIELDS.items()})
    for key in MODES
}


def _validate_profile(values, mode):
    if not isinstance(values, dict) or values.keys() != DEFAULTS[mode].keys():
        raise SettingsError("Incomplete epic shots settings. Restore defaults and try again.",
                            "epic shots 设置不完整，请恢复默认设置后重试。")
    result = dict(values)
    for key in ("human_only", "enabled"):
        if type(result[key]) is not bool:
            raise SettingsError("Check the mode and human player options.", "请检查玩法启用状态和真人筛选选项。")
    rules = result["rules"]
    if not isinstance(rules, list) or not all(isinstance(k, str) and k in RULES for k in rules):
        raise SettingsError("One or more filters are invalid.", "存在无效的筛选条件。")
    result["rules"] = [key for key in RULES if key in rules and
                       not (mode == "team" and RULES[key].get("classic_only"))]
    if result["enabled"] and not result["rules"]:
        raise SettingsError("Select at least one valid filter.", "请至少勾选一项有效的筛选条件。")
    active = {key for rule in result["rules"] for key in RULES[rule]["fields"]}
    for key, field in FIELDS.items():
        value = result[key]
        if key == "distance":
            if (type(value) not in (int, float) or not field["min"] <= value <= field["max"]
                    or round(value, 2) != value):
                raise SettingsError("Enter a distance from 0.01 to 10000 meters with up to two decimal places.",
                                    f"{FIELD_LABELS[key]}须在 0.01～10000 之间，最多保留两位小数。")
            result[key] = int(value) if value == int(value) else value
        elif field["type"] == "number":
            if type(value) is not int or not field["min"] <= value <= field["max"]:
                raise SettingsError(f'{field["label"]} must be an integer from {field["min"]} to {field["max"]}.',
                                    f'{FIELD_LABELS[key]}须为 {field["min"]}～{field["max"]} 的整数。')
        else:
            limit = 4096 if key == "weapons" else 150
            if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
                raise SettingsError(f'{field["label"]} must fit on one line of up to {limit} characters.',
                                    f"{FIELD_LABELS[key]}须为单行文本，最多 {limit} 个字符。")
            words = weapon_tokens(value) if key == "weapons" else value.replace("，", ",").split(",")
            result[key] = ", ".join(s.strip() for s in words if s.strip())
            if len(result[key]) > limit:
                raise SettingsError(f'{field["label"]} cannot exceed {limit} characters.',
                                    f"{FIELD_LABELS[key]}不能超过 {limit} 个字符。")
            if result["enabled"] and key in active and not result[key]:
                raise SettingsError(f'Enter a value for {field["label"]}.', f"请填写{FIELD_LABELS[key]}。")
    if not (result["before"] or result["after"]):
        raise SettingsError("Set Before or After to more than zero seconds.",
                            f'{FIELD_LABELS["before"]}和{FIELD_LABELS["after"]}不能同时为零。')
    return result


def validate_settings(values):
    if isinstance(values, dict) and "include_team" in values:
        # 旧版共用一套条件，距离为厘米。仅在读取时转换，用户保存前不改文件。
        original = dict(values)
        include_team = original.pop("include_team")
        if type(original.get("distance")) is not int or not 1 <= original["distance"] <= 1000000:
            raise SettingsError("The saved distance is invalid. Check the legacy settings.",
                                "保存的距离无效，请检查旧版设置。")
        original["distance"] /= 100
        values = dict(classic=dict(original, enabled=True),
                      team=dict(original, enabled=include_team if original.get("rules") != ["closing"] else False))
    if not isinstance(values, dict) or values.keys() != MODES.keys():
        raise SettingsError("Check both the Classic and Team Deathmatch settings.", "请检查经典和团队竞技两套设置。")
    settings = {}
    for key, title in MODES.items():
        try:
            settings[key] = _validate_profile(values[key], key)
        except ValueError as exc:
            raise SettingsError(f"{title} · {exc}", f"{_MODES_ZH[key]} · {getattr(exc, 'zh', str(exc))}") from exc
    if not any(profile["enabled"] for profile in settings.values()):
        raise SettingsError("Enable at least one game mode.", "请至少启用一种玩法。")
    return settings


def load_settings():
    values = json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig")) if SETTINGS_PATH.exists() else DEFAULTS
    return validate_settings(values)


def save_settings(values):
    settings = validate_settings(values)
    temp = SETTINGS_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(SETTINGS_PATH)
    return settings


def _active(profile):
    keys = {"human_only", "before", "after", "rules"}
    for rule in profile["rules"]:
        keys.update(RULES[rule]["fields"])
    values = {k: profile[k] for k in keys}
    if "headshot" in profile["rules"]:
        # 避免沿用旧版包含爆头补枪的成片和回执。
        values["headshot_version"] = 2
    if "distance" in values:
        values["distance"] = round(values["distance"] * 100)
    return values


def super_suffix(settings):
    # 仅生效的参数参与计算。与旧版含义相同的配置继续使用原成片和回执。
    profiles = validate_settings(settings)
    active = {key: _active(p) for key, p in profiles.items() if p["enabled"]}
    classic = active.get("classic")
    if classic and ("team" not in active or active["team"] == classic):
        active = dict(classic, include_team="team" in active)
    content = json.dumps(active, sort_keys=True).encode()
    return "_super_" + hashlib.sha256(content).hexdigest()[:12]
