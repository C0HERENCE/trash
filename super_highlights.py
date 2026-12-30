"""从单局营地回放标注精彩事件，录像校时并排除未录制时段后再判定连杀。"""
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from datetime import timedelta

from auto_cut import _camp_uid
from super_settings import RULES
from weapon_catalog import weapon_model, weapon_tokens


_COLLISION_DAMAGE = 20


def _tag(event, key, detail=None):
    """保留原有时间表的理由，同时记录稳定的规则名供片段列表和简介使用。"""
    reason = detail or RULES[key]["event_name"]
    if reason not in event["reasons"]:
        event["reasons"].append(reason)
    event.setdefault("categories", {})[key] = reason


def _number(value, default=0):
    try:
        value = float(value)
        return value if math.isfinite(value) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _sample(samples, t, since=0):
    """只用事件之前、同一条命且足够近的采样。"""
    index = bisect_right(samples, (t, math.inf)) - 1
    if index >= 0 and samples[index][0] >= max(since, t - 3):
        return samples[index][1]
    return 0


def _matches(name, keywords):
    name = (name or "").strip().casefold()
    words = [x.strip().casefold() for x in keywords.split(",") if x.strip()]
    return any(word in name for word in words)


def _direct_headshots(rows, me, team):
    """经典要求团灭，团竞允许直接淘汰。两者都要排除对倒地目标的补枪。"""
    candidates = {(t, _camp_uid(k.get("tid"))) for t, k in rows("kills")
                  if _number(k.get("headshot")) == 1 and (team or _number(k.get("bAced")) == 1)
                  and _camp_uid(k.get("cid")) in (None, me)}
    if not candidates:
        return set()

    # 同刻命中倒地血量的射击属于补枪，即使回放缺少对应击倒记录。
    for t, shot in rows("attacks"):
        if _number(shot.get("breath")) > 0:
            candidates.discard((t, _camp_uid(shot.get("tid"))))

    targets = {uid for _, uid in candidates}
    history = defaultdict(list)
    for key, field in (("beats", "tid"), ("heals", "tid"), ("revivals", "uid"), ("kills", "tid")):
        for t, row in rows(key, None):
            uid = _camp_uid(row.get(field))
            if uid in targets and (key != "heals" or _number(row.get("step")) == 2):
                history[uid].append((t, key))
    direct = set()
    for t, uid in candidates:
        # 只看本次淘汰前的状态，救起、复活或上一条命的结束会清除此前的倒地。
        prior = ((ts, key == "beats") for ts, key in history[uid] if ts < t or (ts == t and key != "kills"))
        _, downed = max(prior, default=(-1, False))
        if not downed:
            direct.add((t, uid))
    return direct


def _parachute_windows(rows, victims):
    """按目标区分每次跳伞。仅使用有起止证据的区间，不把普通腾空当成跳伞。"""
    phases = defaultdict(list)
    for t, row in rows("parachutes", None):
        uid = _camp_uid(row.get("uid"))
        if uid in victims:
            phases[uid].append((t, _number(row.get("bJump"), -1)))
    for t, row in rows("revivals", None):
        uid = _camp_uid(row.get("uid"))
        if uid in phases:
            phases[uid].append((t, -1))

    windows = defaultdict(list)
    for uid, changes in phases.items():
        start = None
        for t, phase in sorted(changes):
            if phase == 1:
                start = t
            elif phase == 2:
                # 部分回放从开伞阶段才开始记录。
                if start is None:
                    start = t
            else:
                if phase == 0 and start is not None and start < t:
                    windows[uid].append((start, t))
                start = None
    return windows


def _vehicle_windows(rows, riders):
    """按玩家配对同一辆载具的上下车记录，驾驶员和乘客都有各自的记录。"""
    changes = defaultdict(list)
    for key in ("revivals", "drives"):
        for t, row in rows(key, None):
            uid = _camp_uid(row.get("uid"))
            if uid in riders:
                changes[uid].append((t, row if key == "drives" else None))

    windows = defaultdict(list)
    for uid, records in changes.items():
        boarding = None
        for t, row in sorted(records, key=lambda item: item[0]):
            state = _number(row.get("bDrive"), -1) if row else -1
            if state == 1:
                boarding = (t, row)
                continue
            if state == 0 and boarding:
                begin, vehicle = boarding
                if begin < t and _camp_uid(vehicle.get("objid")) == _camp_uid(row.get("objid")):
                    driver = _number(vehicle.get("bIsDriver")) == 1
                    windows[uid].append((begin, t, vehicle.get("name") or row.get("name"), driver))
            boarding = None
    return windows


def _ram_hits(rows, me, rides):
    """碰撞伤害也包括自己撞伤，必须核对实际驾驶员和受害者。"""
    driving = [(begin, end, name) for begin, end, name, driver in rides if driver]
    if not driving:
        return
    # 撞倒时 beats.uid 常为空。用同一目标、同一时刻的碰撞扣血确认来源。
    causes = defaultdict(set)
    for t, row in rows("healthChanges", None):
        if _number(row.get("reason")) == _COLLISION_DAMAGE and _number(row.get("health"), -1) == 0:
            causes[t, _camp_uid(row.get("uid"))].add(_camp_uid(row.get("causer")))

    for key, kind, actor in (("beats", "击倒", "uid"), ("kills", "淘汰", "cid")):
        for t, row in rows(key, None):
            if _number(row.get("damageType")) != _COLLISION_DAMAGE:
                continue
            victim = _camp_uid(row.get("tid"))
            # kills.uid 是淘汰归属，最后一击可能由另一位玩家完成。
            sources = set(causes.get((t, victim), ()))
            source = _camp_uid(row.get(actor))
            if source:
                sources.add(source)
            if sources != {me}:
                continue
            for begin, end, name in driving:
                if begin <= t <= end:
                    action = "撞倒" if kind == "击倒" else "撞死"
                    yield t, kind, victim, f"本人驾驶{name or '载具'}{action}敌人"
                    break


def enrich_events(data, start, hero, targets, resources, hits, settings, team):
    """保留所有击倒和淘汰供计数校验及 HUD 校时，其他事件只提取已启用的类型。"""
    me = _camp_uid(hero["uid"])
    settings = settings["team" if team else "classic"]
    enabled = set(settings["rules"])
    weapons = {w.casefold() for w in weapon_tokens(settings["weapons"])} if "weapon" in enabled else set()
    roster = data.get("players") or data.get("basePlayerInfos") or []
    own_team = _camp_uid(hero.get("teamid"))
    mates = {_camp_uid(p.get("uid")) for p in roster if own_team and _camp_uid(p.get("teamid")) == own_team}
    mates.difference_update((None, me))

    def rows(key, actor="uid", clock="time"):
        for row in data.get(key) or []:
            if actor and _camp_uid(row.get(actor)) != me:
                continue
            t = _number(row.get(clock), -1)
            if 0 <= t < 86400:
                yield t, row

    def opponent(uid):
        target = targets.get(uid)
        return target if target and (not settings["human_only"] or target[1] is False) else None

    def name(row, key="resid"):
        return (resources.get(str(row.get(key))) or {}).get("name")

    deaths = sorted((t, _camp_uid(e.get("uid")) or "") for t, e in rows("kills", "tid"))
    revives = sorted(t for t, _ in rows("revivals"))
    death_times = [t for t, _ in deaths]
    events = []

    def life_at(t):
        # 同刻互换人头仍属于前一条命，复活时刻属于新一条命。
        return bisect_left(death_times, t) + bisect_right(revives, t)

    def life_state(t):
        death_index = bisect_left(death_times, t) - 1
        revive_index = bisect_right(revives, t) - 1
        since = revives[revive_index] if revive_index >= 0 else 0
        return death_index, since, death_index >= 0 and death_times[death_index] >= since

    def add(t, kind, rule, target=None, weapon=None, detail=None):
        event = dict(type=kind, offset=t, event_ts=start + timedelta(seconds=t),
                     target=target[0] if target else None, target_is_ai=target[1] if target else None,
                     weapon=weapon, life=life_at(t), reasons=[])
        if rule:
            _tag(event, rule, detail)
        events.append(event)
        return event

    incoming = defaultdict(list)
    finishing = defaultdict(list)
    if enabled & {"burst", "hurt", "counter", "finish"}:
        for t, row in rows("attacks", None):
            actor, victim = _camp_uid(row.get("uid")), _camp_uid(row.get("tid"))
            points = _number(row.get("hurt"))
            if victim == me and opponent(actor) and points > 0:
                incoming[actor].append(t)
                if "hurt" in enabled and points >= settings["hurt"]:
                    add(t, "受击", "hurt", opponent(actor), name(row), f"单次受击 {points:g}")
            elif actor == me and opponent(victim):
                if "finish" in enabled:
                    finishing[victim].append(t)
                if "burst" in enabled and points > 0:
                    add(t, "命中", None, opponent(victim), name(row))["points"] = points

    hp = sorted((t, _number(e.get("hp"))) for t, e in rows("tickPlayerLow", "id", "t")) if "low_hp" in enabled else []
    alive = sorted((t, _number(e.get("num"))) for t, e in rows("tickGames", None, "t")) if "closing" in enabled and not team else []
    marks = defaultdict(list)
    if "wonderful" in enabled:
        for t, e in rows("wonderfuls"):
            marks[_camp_uid(e.get("tid"))].append(t)
    leaders = [t for t, _ in rows("maxKillers")] if "leader" in enabled else []
    direct_headshots = _direct_headshots(rows, me, team) if "headshot" in enabled else set()
    jumps = {}
    riders = {me} if enabled & {"own_vehicle_hit", "vehicle_ram"} else set()
    if enabled & {"parachute_hit", "vehicle_hit"}:
        victims = {_camp_uid(raw.get("tid")) for _, raw in hits}
        if "parachute_hit" in enabled and not team:
            jumps = _parachute_windows(rows, victims)
        if "vehicle_hit" in enabled:
            riders.update(victims)
    rides = _vehicle_windows(rows, riders) if riders else {}

    for event, raw in hits:
        t, victim = event["offset"], _camp_uid(raw.get("tid"))
        event.update(life=life_at(t), reasons=[])
        events.append(event)
        if not opponent(victim):
            continue
        death_index, since, delayed = life_state(t)
        if delayed:
            event["delayed"] = True
        kill = event["type"] == "淘汰"
        health, remaining = _sample(hp, t, since), _sample(alive, t)
        # 营地的 distance 与 src、dst 坐标同为厘米，按未舍入的值判断阈值。
        distance = _number(raw.get("distance")) / 100

        def mark(key, label=None):
            if key in enabled:
                _tag(event, key, label)

        def mark_ride(uid, key, label):
            for begin, end, vehicle, _ in rides.get(uid, ()):
                # 营地会在击倒或淘汰的同一时刻记下车，不给下车后的事件额外宽限。
                if begin <= t <= end:
                    mark(key, f"{label}（{vehicle}）" if vehicle else label)
                    break

        if _number(raw.get("headshot")) == 1:
            if not kill:
                mark("headshot", "爆头击倒")
            elif not delayed and (t, victim) in direct_headshots:
                mark("headshot", "直接爆头淘汰" if team else "爆头直接淘汰敌方小队最后一人")
        if any(begin <= t < end for begin, end in jumps.get(victim, ())):
            mark("parachute_hit", f"空中{event['type']}（敌人跳伞中）")
        if rides:
            mark_ride(victim, "vehicle_hit", f"{event['type']}载具上的敌人")
            if not event.get("delayed"):
                mark_ride(me, "own_vehicle_hit", f"本人在载具上{event['type']}敌人")
        if kill and _number(raw.get("bAced")) == 1:
            mark("ace")
        if any(abs(ts - t) <= .05 for ts in marks[victim]):
            mark("wonderful")
        if kill and any(abs(ts - t) <= .05 for ts in leaders):
            mark("leader")
        if weapons and weapon_model(event["weapon"]).casefold() in weapons:
            mark("weapon")
        if distance >= settings["distance"]:
            mark("distance", f"距离 {distance:.2f} 米")
        if 0 < health <= settings["health"] and not event.get("delayed"):
            mark("low_hp", f"残血 {health:.1f}")
        if 0 < remaining <= settings["remaining"]:
            mark("closing", f"残局剩余 {remaining:g} 人")
        if not event.get("delayed") and any(since <= ts <= t and t - ts <= settings["counter_seconds"]
                                            for ts in incoming[victim]):
            mark("counter")
        if (kill and not event.get("delayed") and death_index >= 0 and deaths[death_index][1] == victim
                and t - death_times[death_index] <= settings["revenge_seconds"]):
            mark("revenge")

    if "vehicle_ram" in enabled and rides.get(me):
        credited = {(e["offset"], e["type"], _camp_uid(raw.get("tid"))): e for e, raw in hits}
        for t, kind, victim, reason in _ram_hits(rows, me, rides[me]):
            target = opponent(victim)
            _, _, delayed = life_state(t)
            if not target or delayed:
                continue
            event = credited.get((t, kind, victim))
            if event is not None:
                _tag(event, "vehicle_ram", reason)
            else:
                # 补撞他人击倒的敌人时，不能给本人的 HUD 校时和连杀多计一次淘汰。
                label = "击倒" if kind == "击倒" else "撞击补淘汰"
                credited[t, kind, victim] = add(t, label, "vehicle_ram", target, detail=reason)

    for key, kind, rule in (("beats", "被击倒", "knocked"), ("kills", "被淘汰", "death")):
        if rule in enabled:
            for t, e in rows(key, "tid"):
                target = opponent(_camp_uid(e.get("uid")))
                if target:
                    add(t, kind, rule, target, name(e))
    if "revive" in enabled:
        previous = -1
        for t in revives:
            if any(previous < d < t for d, _ in deaths):
                add(t, "复活", "revive")
            previous = t

    if enabled & {"assist", "finish"}:
        for t, e in rows("assists"):
            killer, victim = _camp_uid(e.get("tid")), _camp_uid(e.get("vid"))
            target = opponent(victim)
            if not target:
                continue
            finish = ("finish" in enabled and killer in mates
                      and any(abs(ts - t) <= .1 for ts in finishing[victim])
                      and any(abs(ts - t) <= .05 and _camp_uid(k.get("cid")) == me
                              and _camp_uid(k.get("uid")) == killer and _camp_uid(k.get("tid")) == victim
                              for ts, k in rows("kills", None))
                      and any(0 <= t - ts <= 120 and _camp_uid(k.get("uid")) == killer
                              and _camp_uid(k.get("tid")) == victim for ts, k in rows("beats", None)))
            if finish or "assist" in enabled:
                event = add(t, "助攻", "assist" if "assist" in enabled else None, target)
                if finish:
                    _tag(event, "finish")
    if enabled & {"rescue", "saved", "self_rescue"}:
        for t, e in rows("heals", None):
            if _number(e.get("step")) != 2:
                continue
            actor, patient = _camp_uid(e.get("uid")), _camp_uid(e.get("tid"))
            if actor == patient == me:
                rule = "self_rescue"
            elif actor == me and patient in mates:
                rule = "rescue"
            elif patient == me and actor in mates:
                rule = "saved"
            else:
                continue
            if rule in enabled:
                add(t, RULES[rule]["event_name"], rule)

    if "throw" in enabled:
        for t, e in rows("throwings"):
            victims = {_camp_uid(p.get("uid")) for p in e.get("dmgPlayers") or [] if _number(p.get("val")) > 0}
            affected = [opponent(v) for v in victims if opponent(v)]
            if len(affected) >= settings["throw_count"]:
                effect = _number(e.get("bombTime"))
                target = affected[0] if len(affected) == 1 else (None, affected[0][1] if len({v[1] for v in affected}) == 1 else None)
                event = add(effect if t <= effect < 86400 and effect > 0 else t, "投掷", "throw", target,
                            name(e), f"投掷影响 {len(affected)} 人")
                if target[1] is None:
                    event["mixed"] = True
    if "vehicle" in enabled:
        for t, e in rows("shootVechicles"):
            if _number(e.get("ckill")) == 1 and _number(e.get("hp1")) > 0 and _number(e.get("hp2"), -1) == 0:
                add(t, "击毁载具", "vehicle", weapon=name(e, "wepid"))
    if "skill_damage" in enabled:
        for t, e in rows("spSkillDmg"):
            target = opponent(_camp_uid(e.get("tid")))
            if target and _number(e.get("amount")) > 0:
                add(t, "技能伤害", "skill_damage", target)
    for key, rule in (("skills", "skill"), ("pickUps", "pickup"), ("spSkillCast", "cast"),
                      ("drives", "drive"), ("parachutes", "parachute"), ("reload", "reload"),
                      ("quicksigns", "sign"), ("dance", "dance")):
        if rule not in enabled:
            continue
        for t, e in rows(key):
            label = RULES[rule]["event_name"]
            if rule == "skill":
                label = e.get("skilname")
                if not _matches(label, settings["skill_names"]):
                    continue
            elif rule == "pickup":
                label = name(e)
                if t == 0 or _number(e.get("bPickUp")) != 1 or not _matches(label, settings["items"]):
                    continue
            elif rule == "drive":
                label = ("上车 " if _number(e.get("bDrive")) else "下车 ") + (e.get("name") or "")
            add(t, RULES[rule]["event_name"], rule, detail=label)
    return sorted(events, key=lambda e: e["offset"])


def select_events(events, settings, *, team=False):
    """输入仅限同局同一段连续录像。每个事件可有多个理由，但只参与一次剪辑。"""
    settings = settings["team" if team else "classic"]
    if not settings["enabled"]:
        return []
    enabled = set(settings["rules"])
    candidates = []
    groups = defaultdict(list)
    for original in events:
        if settings["human_only"] and (original.get("target_is_ai") or original.get("mixed")):
            continue
        event = dict(original, reasons=list(original.get("reasons", [])), team=team,
                     categories=dict(original.get("categories", {})),
                     pad_before=settings["before"], pad_after=settings["after"])
        candidates.append(event)
        if not event.get("delayed"):
            groups[event["life"], event["type"]].append(event)
    for (_, kind), batch in groups.items():
        if kind == "淘汰" and "streak" in enabled:
            for n, e in enumerate(batch, 1):
                if n >= settings["streak_count"]:
                    _tag(e, "streak", f"不死 {n} 连杀")
        if kind == "淘汰" and "multi" in enabled:
            seconds, threshold = settings["multi_seconds"], settings["multi_count"]
            reason = f"{seconds} 秒内至少 {threshold} 杀"
        elif kind == "击倒" and "multi_down" in enabled:
            seconds, threshold = settings["down_seconds"], settings["down_count"]
            reason = f"{seconds} 秒内至少 {threshold} 次击倒"
        elif kind == "命中" and "burst" in enabled:
            seconds, threshold = settings["damage_seconds"], settings["damage"]
            reason = f"{seconds} 秒内伤害至少 {threshold}"
        else:
            continue
        window = deque()
        total = 0
        for event in batch:
            window.append(event)
            total += event.get("points", 1)
            while event["offset"] - window[0]["offset"] > seconds:
                total -= window.popleft().get("points", 1)
            if total >= threshold:
                for member in window:
                    _tag(member, {"淘汰": "multi", "击倒": "multi_down", "命中": "burst"}[kind], reason)
    return [event for event in candidates if event["reasons"]]
