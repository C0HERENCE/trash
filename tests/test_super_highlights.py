"""epic shots 的筛选、配置与两种视频来源，离线运行且不触发投稿。"""
import asyncio
import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

import all_in_one as menu
import auto_cut
import concat_clips
import local_media as media
import local_video as local
import main
import super_settings as cfg
from super_highlights import select_events
from weapon_catalog import WEAPON_GROUPS, weapon_model, weapon_tokens


def hit(t, victim=2, actor=1, resid=10, **extra):
    return dict(time=t, uid=actor, tid=victim, resid=resid, **extra)


def profiles(**options):
    return {key: dict(profile, **options) for key, profile in cfg.DEFAULTS.items()}


class SuperTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.enter(patch("builtins.print"))
        self.enter(patch.object(main, "tqdm", side_effect=lambda items, **kwargs: items))
        self.folder = Path(self.enter(tempfile.TemporaryDirectory()))
        self.enter(patch.object(cfg, "SETTINGS_PATH", self.folder / "super_settings.json"))
        self.start = 1700000000
        self.raw = dict(
            base=dict(startTime=self.start),
            players=[dict(uid="1", openid="me", teamid=1), dict(uid=2, teamid=2, name="乙"),
                     dict(uid="3", teamid="1"), dict(uid=5, teamid=2)],
            aiPlayers=[dict(uid=4, teamid=2)], tickWarDog=[dict(objid=6)],
            beats=[], kills=[])
        self.enter(patch.object(auto_cut, "_load_replay_json", return_value=self.raw))
        self.resources = {"10": dict(name="M24狙击枪"), "11": dict(name="M249轻机枪")}
        self.rec = media.Recording(self.folder / "source.mp4", 100, {}, False, list(range(101)), {},
                                   self.start, "录制时间索引")

    def parse(self, settings, team=False):
        return auto_cut.get_wonderful_times("me", "test", resources=self.resources, settings=settings, team=team)

    def chosen(self, *rules, team=False, **params):
        values = profiles()
        values["team" if team else "classic"].update(rules=list(rules), **params)
        settings = cfg.validate_settings(values)
        return select_events(self.parse(settings, team)["events"], settings, team=team)

    def test_classic_headshot_accepts_knock_and_direct_squad_wipe_only(self):
        self.raw["beats"] = [hit(5, headshot=1), hit(15, 5, actor=3)]
        self.raw["kills"] = [hit(6, headshot=1, bAced=1, cid=1), hit(16, 5, headshot=1, bAced=1, cid=1),
                             hit(30, headshot=1, bAced=0), hit(40, 5, headshot=1, bAced=1, cid="1"),
                             hit(50, headshot=1, bAced=1, cid=3), hit(60, 4, headshot=1, bAced=1, cid=1)]
        events = self.chosen("headshot")
        self.assertEqual([(e["offset"], e["type"]) for e in events], [(5, "击倒"), (40, "淘汰")])
        self.assertIn("最后一人", events[-1]["reasons"][0])
        self.assertEqual([e["offset"] for e in self.chosen("headshot", human_only=False)], [5, 40, 60])
        self.assertEqual([e["offset"] for e in self.chosen("headshot", team=True)], [5, 30, 40])
        combined = self.chosen("headshot", "ace")
        self.assertEqual([len(e["reasons"]) for e in combined if e["offset"] in (6, 40)], [1, 2])

    def test_headshot_tracks_target_recovery_and_rejects_downed_damage(self):
        self.raw["beats"] = [hit(40, actor=3), hit(1, actor=3), hit(15, 5), hit(70, 5)]
        self.raw["heals"] = [hit(2, step=2), hit(41, step=1)]
        self.raw["revivals"] = [dict(time=20, uid="5")]
        self.raw["kills"] = [hit(t, uid, headshot=1, bAced=1, cid=1)
                             for t, uid in [(45, 2), (3, 2), (25, 5), (60, 2), (60, 5), (70, 5)]]
        self.raw["attacks"] = [hit(60, 2, breath=10), hit(60, 5, breath=0, hurt=12)]
        for team in (False, True):
            self.assertEqual([(e["offset"], e["target"]) for e in self.chosen("headshot", team=team)],
                             [(3, "乙"), (25, None), (60, None)])

    def test_team_direct_headshot_kept_but_finish_after_knock_excluded(self):
        self.raw["beats"] = [hit(283.166, headshot=0)]
        self.raw["kills"] = [hit(t, cid=1, headshot=1, bAced=0) for t in (285.176, 360)]
        self.raw["attacks"] = [hit(285.176, damagePos=1, breath=19.73, hurt=0),
                               hit(360, damagePos=1, breath=0, hurt=50)]
        self.raw["revivals"] = [dict(time=350, uid=2)]
        self.assertEqual([e["offset"] for e in self.chosen("headshot", team=True)], [360])
        self.assertFalse(self.chosen("headshot"))

    def test_headshot_cache_excludes_old_clips_with_finishing_shots(self):
        settings = profiles(rules=["headshot"])
        settings["team"]["enabled"] = False
        old = {k: settings["classic"][k] for k in ("human_only", "before", "after", "rules")}
        legacy = json.dumps(dict(old, include_team=False), sort_keys=True).encode()
        self.assertNotEqual(cfg.super_suffix(settings), "_super_" + hashlib.sha256(legacy).hexdigest()[:12])
        settings["classic"]["enabled"] = False
        settings["team"]["enabled"] = True
        legacy = json.dumps({"team": old}, sort_keys=True).encode()
        self.assertNotEqual(cfg.super_suffix(settings), "_super_" + hashlib.sha256(legacy).hexdigest()[:12])

    def test_parachute_hit_tracks_target_and_uses_knock_time_before_landing(self):
        self.raw["parachutes"] = [
            dict(uid=2, time=95.864, bJump=0), dict(uid="2", time=32.071, bJump=1),
            dict(uid=2, time=67.484, bJump=2),
            dict(uid=1, time=12, bJump=1), dict(uid=1, time=99, bJump=0)]
        self.raw["airs"] = [dict(uid=5, time=80, inAir=1)]
        self.raw["beats"] = [hit(88.727, headshot=1), hit(90, 5), hit(82, actor=3)]
        self.raw["kills"] = [hit(96), hit(93, 5)]
        chosen = self.chosen("parachute_hit")
        self.assertEqual([(e["type"], e["offset"]) for e in chosen], [("击倒", 88.727)])
        self.assertIn("空中击倒", chosen[0]["reasons"][0])
        combined = self.chosen("parachute_hit", "headshot")
        self.assertEqual([len(e["reasons"]) for e in combined], [2])
        self.assertFalse(self.chosen("parachute_hit", "ace", team=True))

    def test_parachute_kill_boundaries_repeat_jumps_and_incomplete_records(self):
        self.raw["parachutes"] = [dict(uid=2, time=t, bJump=phase) for t, phase in
                                  [(5, 1), (7, 2), (10, 0), (23, 2), (25, 0), (40, 1), (48, 0), (62, 1)]]
        self.raw["revivals"] = [dict(uid="2", time=22), dict(uid=2, time=42)]
        self.raw["beats"] = [hit(t) for t in (4.999, 5, 10, 17, 43, 80)]
        self.raw["kills"] = [hit(24.999)]
        hits = self.chosen("parachute_hit")
        self.assertEqual([e["offset"] for e in hits], [5, 24.999])
        self.assertIn("空中淘汰", hits[1]["reasons"][0])
        self.raw["parachutes"] = []
        self.assertFalse(self.chosen("parachute_hit"))

    def test_parachute_filter_respects_opponent_roster_and_bot_switch(self):
        self.raw["parachutes"] = [dict(uid=uid, time=t, bJump=phase) for uid in (1, 3, 4, 6, 1000)
                                  for t, phase in [(10, 1), (20, 2), (30, 0)]]
        self.raw["kills"] = [hit(15, uid) for uid in (1, 2, 3, 4, 6, 1000)]
        self.assertFalse(self.chosen("parachute_hit"))
        self.assertEqual([e["target_is_ai"] for e in self.chosen("parachute_hit", human_only=False)], [True])

    def test_vehicle_hit_driver_and_passenger_include_same_tick_exit_only(self):
        self.raw["drives"] = [
            dict(uid=2, time=12.375, bDrive=0, objid=81, bIsDriver=0),
            dict(uid="2", time=5, bDrive=1, objid="81", bIsDriver=1, name="吉普车"),
            dict(uid=5, time=8, bDrive=1, objid=81, bIsDriver=0, name="吉普车"),
            dict(uid=5, time=17, bDrive=0, objid=81, bIsDriver=0)]
        self.raw["beats"] = [hit(4.999), hit(12.375, headshot=1), hit(10, 5, actor=3)]
        self.raw["kills"] = [hit(12.376), hit(17), hit(17, 5)]
        for team in (False, True):
            events = self.chosen("vehicle_hit", team=team)
            self.assertEqual([(e["type"], e["offset"]) for e in events], [("击倒", 12.375), ("淘汰", 17)])
            self.assertEqual([e["target"] for e in events], ["乙", None])
            self.assertTrue(all("吉普车" in e["reasons"][0] for e in events))
        self.assertEqual([len(e["reasons"]) for e in self.chosen("vehicle_hit", "headshot")], [2, 1])
        self.assertFalse(self.chosen("drive", "vehicle"))

    def test_vehicle_hit_resets_on_vehicle_change_revival_and_missing_exit(self):
        self.raw["drives"] = [dict(uid=2, time=t, bDrive=on, objid=car) for t, on, car in
                              [(1, 0, 8), (4, 1, 8), (6, 0, 9), (10, 1, 8), (15, 1, 9),
                               (20, 0, 9), (30, 1, 9), (40, 0, 9), (50, 1, 8)]]
        self.raw["revivals"] = [dict(uid="2", time=35)]
        self.raw["beats"] = [hit(t) for t in (0, 5, 12, 16, 36, 55)]
        self.assertEqual([e["offset"] for e in self.chosen("vehicle_hit")], [16])
        self.raw["drives"] = []
        self.assertFalse(self.chosen("vehicle_hit"))

    def test_vehicle_hit_checks_only_the_opponent_and_respects_bot_switch(self):
        self.raw["drives"] = [dict(uid=uid, time=t, bDrive=on, objid=81) for uid in (1, 3, 4, 6, 1000)
                              for t, on in [(10, 1), (20, 0)]]
        self.raw["kills"] = [hit(15, uid) for uid in (1, 2, 3, 4, 6, 1000)]
        self.assertFalse(self.chosen("vehicle_hit"))
        self.assertEqual([e["target_is_ai"] for e in self.chosen("vehicle_hit", human_only=False)], [True])
        self.assertFalse(any("vehicle_hit" in p["rules"] for p in cfg.DEFAULTS.values()))

    def test_own_vehicle_hit_driver_passenger_and_exit_boundaries(self):
        self.raw["drives"] = [
            dict(uid="1", time=10, bDrive=1, objid=81, bIsDriver=1, name="雪橇车"),
            dict(uid=1, time=12.375, bDrive=0, objid="81"),
            dict(uid=1, time=21, bDrive=1, objid=82, bIsDriver=0, name="轿车"),
            dict(uid=1, time=25, bDrive=0, objid=82)]
        self.raw["beats"] = [hit(9.999), hit(10), hit(12.375, 5), hit(11, actor=3)]
        self.raw["kills"] = [hit(12.376), hit(24, 5)]
        for team in (False, True):
            events = self.chosen("own_vehicle_hit", team=team)
            self.assertEqual([(e["type"], e["offset"]) for e in events],
                             [("击倒", 10), ("击倒", 12.375), ("淘汰", 24)])
            self.assertIn("雪橇车", events[0]["reasons"][0])
            self.assertIn("轿车", events[-1]["reasons"][0])
        self.assertFalse(self.chosen("vehicle_hit"))
        self.assertFalse(any("own_vehicle_hit" in p["rules"] for p in cfg.DEFAULTS.values()))

    def test_own_and_enemy_vehicle_rules_are_independent_and_share_one_event(self):
        self.raw["drives"] = [dict(uid=uid, time=t, bDrive=on, objid=car, name=name)
                              for uid, car, name, start, end in [(1, 81, "轿车", 5, 15), (2, 82, "吉普车", 10, 20)]
                              for t, on in [(start, 1), (end, 0)]]
        self.raw["beats"] = [hit(7, 5), hit(12)]
        self.raw["kills"] = [hit(18)]
        self.assertEqual([e["offset"] for e in self.chosen("own_vehicle_hit")], [7, 12])
        self.assertEqual([e["offset"] for e in self.chosen("vehicle_hit")], [12, 18])
        both = self.chosen("own_vehicle_hit", "vehicle_hit")
        self.assertEqual([(e["offset"], len(e["reasons"])) for e in both], [(7, 1), (12, 2), (18, 1)])
        self.assertEqual(both[1]["reasons"], ["击倒载具上的敌人（吉普车）", "本人在载具上击倒敌人（轿车）"])

    def test_own_vehicle_hit_checks_opponents_death_revival_and_incomplete_rides(self):
        self.raw["drives"] = [dict(uid=1, time=t, bDrive=on, objid=81) for t, on in
                              [(10, 1), (20, 0), (30, 1), (40, 0), (50, 1)]]
        self.raw["kills"] = [hit(12, 3), hit(13, 4), hit(15, 1, 2), hit(16), hit(36), hit(55)]
        self.raw["revivals"] = [dict(uid=1, time=35)]
        self.assertFalse(self.chosen("own_vehicle_hit"))
        self.assertEqual([e["offset"] for e in self.chosen("own_vehicle_hit", human_only=False)], [13])

    def test_vehicle_ram_uses_damage_source_for_missing_attacker_and_keeps_kill_count(self):
        self.raw["drives"] = [dict(uid=1, time=300, bDrive=1, objid=81, bIsDriver=1, name="吉普车"),
                              dict(uid=1, time=321, bDrive=0, objid=81, bIsDriver=0)]
        self.raw["beats"] = [hit(308.709, actor=0, resid=0, damageType=20)]
        self.raw["kills"] = [hit(310.515, cid="1", resid=-1, damageType=20)]
        self.raw["healthChanges"] = [
            dict(time=308.709, uid=2, reason=20, causer=1, health=36.5),
            dict(time=308.709, uid="2", reason=20, causer="1", health=0),
            dict(time=310.515, uid=2, reason=20, causer=1, health=0)]
        for team in (False, True):
            events = self.chosen("vehicle_ram", team=team)
            self.assertEqual([(e["offset"], e["type"]) for e in events], [(308.709, "击倒"), (310.515, "淘汰")])
            self.assertIn("吉普车撞倒", events[0]["reasons"][0])
            self.assertIn("吉普车撞死", events[1]["reasons"][0])
        both = self.chosen("vehicle_ram", "own_vehicle_hit")
        self.assertEqual(len(both), 2)
        self.assertEqual(len(both[1]["reasons"]), 2)
        self.assertFalse(any("vehicle_ram" in p["rules"] for p in cfg.DEFAULTS.values()))

    def test_vehicle_ram_rejects_passenger_shooting_explosion_and_unconfirmed_sources(self):
        self.raw["drives"] = [dict(uid=1, time=t, bDrive=on, bIsDriver=driver, objid=81)
                              for t, on, driver in [(2, 1, 0), (7, 0, 0), (10, 1, 1), (25, 0, 0), (30, 1, 1)]]
        self.raw["beats"] = [hit(5, damageType=20), hit(11, damageType=4), hit(12, damageType=21),
                             hit(13, actor=0, damageType=20), hit(14, damageType=20),
                             hit(15, 3, damageType=20), hit(16, 4, damageType=20), hit(19, actor=0, damageType=20),
                             hit(25.001, damageType=20), hit(32, damageType=20)]
        self.raw["kills"] = [hit(18, victim=1, actor=2)]
        self.raw["revivals"] = [dict(uid=1, time=27)]
        self.raw["healthChanges"] = [
            dict(time=13, uid=5, reason=20, causer=1, health=0),
            dict(time=13.001, uid=2, reason=20, causer=1, health=0),
            dict(time=14, uid=2, reason=20, causer=5, health=0),
            dict(time=17, uid=2, reason=20, causer=1, health=40),
            dict(time=19, uid=2, reason=20, causer=1, health=0)]
        self.assertFalse(self.chosen("vehicle_ram"))
        self.assertEqual([e["offset"] for e in self.chosen("vehicle_ram", human_only=False)], [16])

    def test_vehicle_ram_uses_finisher_not_kill_credit_for_impact(self):
        self.raw["drives"] = [dict(uid=1, time=2, bDrive=1, objid=81, bIsDriver=1),
                              dict(uid=1, time=20, bDrive=0, objid=81)]
        self.raw["kills"] = [hit(5, cid=3, damageType=20), hit(8, 5, actor=3, cid=1, damageType=20),
                             hit(12, cid=1, damageType=4)]
        settings = profiles(rules=["vehicle_ram"])
        info = self.parse(settings)
        self.assertEqual([e["offset"] for e in info["events"] if e["type"] == "淘汰"], [5, 12])
        self.assertEqual([(e["offset"], e["type"]) for e in select_events(info["events"], settings)],
                         [(8, "撞击补淘汰")])

    def test_only_opponents_and_deduplicated_labels(self):
        self.raw["kills"] = [hit(2, i, headshot=1, bAced=1) for i in (1, 2, 3, 4, 6, 1000)]
        self.raw["wonderfuls"] = [hit(2.04), hit(2.04)]
        self.raw["maxKillers"] = [dict(uid=1, time=2)]
        events = self.chosen("ace", "headshot", "wonderful", "leader")
        self.assertEqual(len(events), 1)
        self.assertEqual(len(set(events[0]["reasons"])), 4)
        self.assertEqual(len(self.chosen("headshot", human_only=False)), 2)
        self.raw["wonderfuls"] = [hit(2, 5), hit(2.06)]
        self.assertFalse(self.chosen("wonderful"))

    def test_subsecond_window_uses_only_recorded_kills_and_resets_each_life(self):
        self.raw["kills"] = [hit(t) for t in (1.02, 7, 16.1, 22, 32)]
        self.raw["beats"] = [hit(6)]
        self.assertEqual([e["offset"] for e in self.chosen("multi")], [7, 16.1, 22])
        self.raw["kills"].append(hit(15, 1, 4))
        self.raw["revivals"] = [dict(uid=1, time=15.5)]
        self.assertFalse(self.chosen("multi"))
        self.assertEqual([e["offset"] for e in self.chosen("streak", streak_count=3)], [32])
        self.raw["kills"].append(hit(23, 4))
        self.assertFalse(self.chosen("multi"))
        self.assertEqual(len(self.chosen("multi", human_only=False)), 4)
        self.raw["beats"].append(hit(10, 5))
        self.assertEqual(len(self.chosen("multi_down")), 2)

    def test_same_tick_trade_counts_but_delayed_kills_do_not_join_streak(self):
        self.raw["kills"] = [hit(2), hit(4), hit(5, 1, 2), hit(5), hit(6, headshot=1), hit(7)]
        self.assertEqual([e["offset"] for e in self.chosen("multi")], [2, 4, 5])
        self.assertEqual([e["offset"] for e in self.chosen("streak", streak_count=2)], [4, 5])
        self.assertFalse(self.chosen("revenge"))
        self.assertFalse(self.chosen("headshot"))
        events = self.parse(profiles(rules=["headshot"]))["events"]
        self.assertTrue(next(e for e in events if e["offset"] == 6)["delayed"])

    def test_model_distance_and_recent_samples(self):
        self.raw["kills"] = [hit(5, distance=12000), hit(11, resid=11)]
        self.raw["tickPlayerLow"] = [dict(id=1, t=4, hp=20), dict(id=2, t=5, hp=100)]
        self.raw["tickGames"] = [dict(t=4, num=9), dict(t=12, num=2)]
        events = self.chosen("distance", "weapon", "low_hp", "closing", weapons="m24，AWM")
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0]["reasons"]), 4)
        self.assertFalse(self.chosen("closing", "assist", team=True))
        self.raw["tickPlayerLow"].append(dict(id=1, t=5, hp=0))
        self.assertFalse(self.chosen("low_hp"))

    def test_incoming_outgoing_and_revenge(self):
        self.raw["kills"] = [hit(3, 1, 2), hit(8), hit(10, 5)]
        self.raw["beats"] = [hit(1, 1, 2)]
        self.raw["revivals"] = [dict(uid=1, time=t) for t in (0, 4, 5)]
        self.raw["attacks"] = [hit(6, 1, 5, hurt=80), hit(7, hurt=70), hit(7.5, 4, hurt=100),
                               hit(8, 3, hurt=100), hit(9, 5, hurt=80)]
        events = self.chosen("counter", "revenge", "hurt", "burst", "knocked", "death", "revive")
        self.assertEqual([e["offset"] for e in events], [1, 3, 4, 6, 7, 8, 9, 10])
        self.assertEqual([e["offset"] for e in self.chosen("counter")], [10])
        self.assertEqual([e["offset"] for e in self.chosen("revenge")], [8])
        self.assertFalse(self.chosen("burst", damage=151))

    def test_assists_finish_and_completed_rescues(self):
        self.raw.update(assists=[hit(15, 3, vid=2)], attacks=[hit(14.95)], beats=[hit(8, 2, 3)],
                        kills=[hit(15, 2, 3, cid=1)], heals=[hit(1, 3, step=1), hit(10, 3, step=2),
                        hit(20, 1, 3, step=2), hit(21, 1, 2, step=2), hit(30, 1, step=2)])
        events = self.chosen("assist", "finish", "rescue", "saved", "self_rescue")
        self.assertEqual([e["offset"] for e in events], [10, 15, 20, 30])
        self.assertEqual(len(events[1]["reasons"]), 2)
        self.raw["attacks"].clear()
        self.assertFalse(self.chosen("finish"))

    def test_throw_at_effect_vehicle_and_personal_actions(self):
        affected = [dict(uid=i, val=1) for i in (1, 2, 2, 3, 4, 6)]
        self.raw.update(throwings=[hit(1, bombTime=4, dmgPlayers=affected), hit(-1, dmgPlayers=affected)],
                        shootVechicles=[hit(10, ckill=1, hp1=100, hp2=0), hit(11, ckill=1, hp1=10)],
                        spSkillDmg=[hit(19, amount=5), hit(20, 3, amount=10)],
                        skills=[hit(21, skilname="使用背负"), hit(22, skilname="未知")],
                        pickUps=[hit(0, bPickUp=1), hit(23, bPickUp=1), hit(24, bPickUp=0)])
        self.assertFalse(self.chosen("throw", throw_count=2))
        self.assertTrue(self.chosen("throw", throw_count=2, human_only=False)[0]["mixed"])
        events = self.chosen("throw", "vehicle", "skill_damage", "skill", "pickup", items="M24")
        self.assertEqual([e["offset"] for e in events], [4, 10, 19, 21, 23])
        self.raw["throwings"][0]["bombTime"] = 0
        self.assertEqual(self.chosen("throw")[0]["offset"], 1)
        for key, rule in (("spSkillCast", "cast"), ("drives", "drive"), ("parachutes", "parachute"),
                          ("reload", "reload"), ("quicksigns", "sign"), ("dance", "dance")):
            self.raw[key] = [hit(12), hit(13, actor=2)]
            self.assertEqual([e["offset"] for e in self.chosen(rule)], [12])

    def test_local_counter_uses_all_kills_then_applies_custom_times(self):
        self.raw["kills"] = [hit(10, 4), hit(22.5, headshot=1, bAced=1, cid=1), hit(30), hit(71)]
        settings = cfg.save_settings(profiles(rules=["headshot"], before=2, after=1))
        info = self.parse(settings)
        with patch.object(media, "_counter_changes", side_effect=[[(10, 80)], [(22.8, 90)], [(30, 60)], [(71, 90)]]):
            clips = media.align_events(self.rec, [info], mode="super")
        self.assertEqual([(s["start"], s["end"]) for s in clips], [(20, 24)])
        self.assertEqual(len(clips[0]["events"]), 1)
        self.assertEqual(clips[0]["events"][0]["hud_time"], 22.8)

    def test_local_team_uses_strong_clock_and_excludes_unrecorded_kills(self):
        self.raw["kills"] = [hit(t) for t in (94, 98, 101)]
        settings = cfg.save_settings(profiles(rules=["multi"]))
        info = self.parse(settings, True)
        with patch.object(media, "_counter_changes", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "Upload skipped"):
                media.align_events(self.rec, [info], mode="super")
            settings["team"]["multi_count"] = 2
            cfg.save_settings(settings)
            clips = media.align_events(self.rec, [info], mode="super")
            self.assertEqual([(s["start"], s["end"]) for s in clips], [(82, 100)])
            self.rec.clock = "文件名时间"
            with self.assertRaisesRegex(ValueError, "Team Deathmatch"):
                media.align_events(self.rec, [info], mode="super")

    def test_receipts_separated_only_by_active_settings(self):
        source = self.rec.path
        source.write_bytes(b"source")
        key = local._sha256(source)
        first = local._output_folder(source, key, mode="super")
        first.mkdir()
        local._write(first / "bilibili_receipt.json", dict(bvid="old", mode="super", source_sha256=key))
        upload = Mock()
        with patch.object(local, "_prepare") as prepare:
            self.assertEqual(local.run(source, {}, upload, mode="super"), 0)
            prepare.assert_not_called()
        upload.assert_not_called()
        cfg.save_settings(profiles(weapons="M416"))
        self.assertEqual(local._output_folder(source, key, mode="super"), first)
        cfg.save_settings(profiles(multi_count=4))
        self.assertNotEqual(local._output_folder(source, key, mode="super"), first)

    def test_menu_settings_do_not_start_a_job(self):
        path = self.folder / "clip_mode.json"
        self.enter(patch.object(menu, "CLIP_MODE_PATH", path))
        self.enter(patch.object(menu, "run_highlight_pipeline", side_effect=AssertionError("不应下载")))
        with patch.object(menu, "_prompt", side_effect=["11", "4", "3", "0"]), \
                patch.object(menu, "do_super_settings") as edit:
            self.assertEqual(menu.main(), 0)
            edit.assert_called_once_with()
        self.assertEqual(menu._load_clip_mode(), "super")
        saved = path.read_bytes()
        for cancel in ("0", ""):
            with patch.object(menu, "_prompt", side_effect=["11", "9", "S", "4", cancel, "0"]), \
                    patch.object(menu, "do_super_settings") as edit:
                self.assertEqual(menu.main(), 0)
                edit.assert_called_once_with()
            self.assertEqual(path.read_bytes(), saved)

    def test_invalid_mode_blocks_jobs_until_repaired_and_failed_save_keeps_selection(self):
        path = self.folder / "clip_mode.json"
        self.enter(patch.object(menu, "CLIP_MODE_PATH", path))
        path.write_text('{"mode":"invalid"}', encoding="utf-8")
        handlers = {name: Mock() for name in ("do_download", "do_all_in_one", "do_all_in_one_recent",
                                             "do_local_video", "_schedule_shutdown")}
        with patch.multiple(menu, **handlers), patch.object(menu, "_prompt", side_effect=[
                "2", "5", "6", "7", "8", "10", "11", "1", "0"]):
            self.assertEqual(menu.main(), 0)
        for handler in handlers.values():
            handler.assert_not_called()
        self.assertEqual(menu._load_clip_mode(), "human")
        with patch.object(menu, "_prompt", side_effect=["11", "2", "0"]), \
                patch.object(Path, "replace", side_effect=PermissionError("只读")):
            self.assertEqual(menu.main(), 0)
        self.assertEqual(menu._load_clip_mode(), "human")

    def api(self, path, data=None):
        async def request():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
                return await client.get(path) if data is None else await client.post(path, json=data)
        return asyncio.run(request())

    def test_web_settings_roundtrip_and_validation(self):
        url = "/api/super-settings"
        page = self.api(url).json()
        self.assertEqual(page["settings"], cfg.DEFAULTS)
        self.assertTrue(page["settings"]["classic"]["human_only"])
        self.assertEqual(page["weapon_groups"], WEAPON_GROUPS)
        labels = [spec["label"] for spec in page["fields"].values()]
        for group in page["groups"]:
            labels.append(group["title"])
            for rule in group["rules"]:
                labels.extend((rule["label"], rule["hint"]))
        for category, names in page["weapon_groups"].items():
            labels.extend(page["weapon_labels"].get(name, name) for name in [category, *names])
        self.assertNotRegex(" ".join(labels), r"[\u4e00-\u9fff]")
        self.assertIn("Honey Badger", labels)
        settings = profiles(rules=["weapon"], weapons="M24，awm", after=8)
        self.assertEqual(self.api(url, settings).json()["settings"]["team"]["weapons"], "M24, AWM")
        saved = cfg.load_settings()
        self.assertEqual(self.api(url).json()["settings"], saved)
        for invalid in (dict(rules=[]), dict(weapons="，"), dict(after=True), dict(before=-1),
                        dict(human_only=0), dict(rules=["typo"]), dict(before=0, after=0), dict(multi_count=1),
                        dict(weapons="x"*4097), dict(distance=0), dict(distance=99.999), dict(distance=True)):
            self.assertEqual(self.api(url, dict(settings, team=dict(settings["team"], **invalid))).status_code, 400)
            self.assertEqual(cfg.load_settings(), saved)
        self.assertEqual(self.api(url, profiles(enabled=False)).status_code, 400)
        with patch.object(main, "_ensure_cookie") as login:
            self.assertEqual(self.api("/api/run", dict(mode="super", super_settings={})).status_code, 400)
            login.assert_not_called()

    def test_replay_team_tab_stream_gap_and_export_without_own_kills(self):
        self.raw.update(kills=[hit(t) for t in (12, 16, 22)], heals=[hit(55, 3, step=2)])
        client = Mock()
        client.account_manager.role_list = [dict(openid="me", roleId=1)]
        client.get_battle_mode_tabs.return_value = [
            dict(tabName=k, tabIndex=i, modeList=[dict(name="全部", mode="101")])
            for i, k in enumerate(("计分", "团竞", "地铁"))]
        client.get_pubg_battle_list.side_effect = lambda **kw: dict(
            list=[dict(battleId="t", startime=self.start, mapDesc="经典团竞")] if kw["tabIndex"] == 1 else [], hasMore=0)
        client.parse_replay_data.return_value = dict(reviewStatus=3)
        client.get_pubg_replay_data.return_value = dict(dataUrl="test")
        self.enter(patch.multiple(main, CLIP_ROOT=self.folder, _ensure_cookie=lambda: "test",
                                  list_account_paths=lambda: ["test"], g4p_login=lambda **kwargs: client,
                                  _fetch_bili_replays=lambda _: [dict(live_key="42", start_time=self.start, end_time=self.start+100)],
                                  get_streams=lambda _: [dict(start_time=self.start+a, end_time=self.start+b, stream="test")
                                                         for a, b in [(0, 20), (21, 100)]]))
        cut = self.enter(patch.object(main, "cut_hls_segment", side_effect=lambda *a, **kw: Path(kw["output_path"]).touch()))
        settings = profiles(rules=["multi"])
        self.assertFalse(main.run_highlight_pipeline(False, ["42"], "super", super_settings=settings)["success_count"])
        self.assertEqual([c.kwargs["tabIndex"] for c in client.get_pubg_battle_list.call_args_list], [0, 1])
        cut.assert_not_called()
        # 断播前的事件即使要求保留后 30 秒，也只能剪到该段码流结束。
        self.raw["kills"][1]["headshot"] = 1
        padded = dict(settings, team=dict(settings["team"], rules=["headshot"], before=2, after=30))
        main.run_highlight_pipeline(False, ["42"], "super", super_settings=padded)
        cut.assert_called_once()
        self.assertEqual((cut.call_args.kwargs["start"], cut.call_args.kwargs["duration"]), (14, 6))
        self.raw["kills"].clear()
        settings["team"].update(rules=["rescue"], before=3, after=1)
        result = self.api("/api/run", dict(mode="super", live_keys=["42"], super_settings=settings)).json()["result"]
        report = result["replay_results"][0]
        self.assertEqual(report["success_count"], 1)
        # 第二段码流从 21 秒开始，回放第 52 秒对应码流第 31 秒。
        self.assertEqual((cut.call_args.kwargs["start"], cut.call_args.kwargs["duration"]), (31, 4))
        self.assertIn("救起队友", Path(report["timeline_path"]).read_text(encoding="utf8"))
        folder = Path(report["output_dir"])
        self.assertEqual(menu._replay_key_from_folder(folder.name), "42")
        self.assertEqual(concat_clips.collect_clips(folder)[0], [Path(report["clip_files"][0])])
        client.get_pubg_battle_list.reset_mock()
        settings["team"]["enabled"] = False
        self.assertFalse(main.run_highlight_pipeline(False, ["42"], "super", super_settings=settings)["success_count"])
        self.assertEqual(client.get_pubg_battle_list.call_count, 1)
        client.get_pubg_battle_list.reset_mock()
        settings["classic"]["enabled"] = False
        settings["team"]["enabled"] = True
        self.assertEqual(main.run_highlight_pipeline(False, ["42"], "super", super_settings=settings)["success_count"], 1)
        self.assertEqual([c.kwargs["tabIndex"] for c in client.get_pubg_battle_list.call_args_list], [1])

    def test_weapon_catalog_roundtrip_and_exact_matches(self):
        names = [name for group in WEAPON_GROUPS.values() for name in group]
        self.assertEqual(len(names), len(set(names)))
        settings = profiles(rules=["weapon"])
        settings["team"]["weapons"] = ", ".join(names + ["自填新型号"])
        cfg.save_settings(settings)
        self.assertEqual(weapon_tokens(cfg.load_settings()["team"]["weapons"]), names + ["自填新型号"])
        self.assertEqual(weapon_tokens("m24，M24狙击枪, M249, AS50 狙击枪"), ["M24", "M249", "AS50"])
        self.assertEqual(weapon_model("短管霰弹枪"), "短管霰弹枪")
        self.raw["kills"] = [hit(1), hit(2, resid=11)]
        self.assertEqual([e["offset"] for e in self.chosen("weapon", weapons="M24")], [1])

    def test_meter_threshold_for_both_event_types(self):
        self.raw["kills"] = [hit(1, distance=9999.999), hit(2, distance=10000)]
        self.raw["beats"] = [hit(3, distance=6693.01318), hit(4, distance=0), hit(5)]
        self.assertEqual([e["offset"] for e in self.chosen("distance")], [2])
        self.assertEqual([e["offset"] for e in self.chosen("distance", distance=66.94)], [1, 2])
        self.assertIn("66.93 米", self.chosen("distance", distance=66.93)[-1]["reasons"][0])

    def test_load_legacy_config_converts_cm_once_and_keeps_output_folder(self):
        old = dict(cfg.DEFAULTS["classic"], include_team=True, distance=12345, rules=["streak", "distance"],
                   streak_count=6)
        old.pop("enabled")
        content = json.dumps(old)
        cfg.SETTINGS_PATH.write_text(content, encoding="utf8")
        settings = cfg.load_settings()
        self.assertEqual(cfg.SETTINGS_PATH.read_text(encoding="utf8"), content)
        self.assertEqual(settings["team"]["distance"], 123.45)
        self.assertEqual(settings["classic"]["streak_count"], 6)
        self.assertEqual(cfg.load_settings(), cfg.save_settings(settings))
        self.assertEqual(cfg.load_settings(), settings)
        signature = {k: old[k] for k in ("human_only", "include_team", "before", "after", "rules", "streak_count", "distance")}
        expected = hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()[:12]
        self.assertEqual(cfg.super_suffix(settings), "_super_" + expected)
        settings["team"]["streak_count"] = 3
        self.assertNotEqual(cfg.super_suffix(settings), "_super_" + expected)
        old["include_team"] = False
        self.assertFalse(cfg.validate_settings(old)["team"]["enabled"])

    def test_mixed_recording_keeps_independent_targets_weapons_and_padding(self):
        settings = profiles(rules=["weapon"])
        settings["classic"].update(weapons="M24", before=2, after=1)
        settings["team"].update(weapons="M249", human_only=False, before=6, after=4)
        self.raw["kills"] = [hit(10, 4), hit(22), hit(35, resid=11)]
        classic = self.parse(settings)
        self.raw["kills"] = [hit(60), hit(80, 4, resid=11)]
        team = self.parse(settings, True)
        with patch.object(media, "_counter_changes", side_effect=[[(10, 70)], [(22, 80)], [(35, 90)]]):
            clips = media.align_events(self.rec, [classic, team], mode="super", settings=settings)
        self.assertEqual([(c["start"], c["end"]) for c in clips], [(20, 23), (74, 84)])
        self.assertEqual([c["events"][0]["team"] for c in clips], [False, True])
        settings["classic"]["enabled"] = False
        with patch.object(media, "_counter_changes", side_effect=AssertionError):
            clips = media.align_events(self.rec, [classic, team], mode="super", settings=settings)
        self.assertEqual([(c["start"], c["end"]) for c in clips], [(74, 84)])

    def test_each_mode_has_its_own_streak_and_disabled_edits_do_not_invalidate_cache(self):
        settings = profiles(rules=["streak"], streak_count=3)
        settings["team"]["streak_count"] = 2
        self.raw["kills"] = [hit(1), hit(2), hit(3)]
        for team, expected in ((False, [3]), (True, [2, 3])):
            info = self.parse(settings, team)
            self.assertEqual([e["offset"] for e in select_events(info["events"], settings, team=team)], expected)
        settings["team"]["enabled"] = False
        first = cfg.super_suffix(settings)
        settings["team"]["streak_count"] = 7
        self.assertEqual(cfg.super_suffix(settings), first)
