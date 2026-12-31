"""仅用离线的营地事件、临时目录和测试视频元数据验证标签、归档与成片时间点。"""
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import auto_cut
import clip_catalog as catalog
import main
import replay_clock
import super_settings
import ui_language


class CatalogTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.folder = Path(self.enter(tempfile.TemporaryDirectory()))
        self.enter(patch.object(ui_language, "_active", "zh"))
        self.enter(patch.object(super_settings, "SETTINGS_PATH", self.folder / "rules.json"))
        self.enter(patch("requests.Session.request", side_effect=AssertionError("Unexpected network request")))
        self.start = 1700000000
        self.raw = dict(base={"startTime": self.start}, players=[
            dict(uid=1, openid="private-hero", url="private-avatar", teamid=1),
            dict(uid=2, openid="private-other", name="player", teamid=2)],
            aiPlayers=[dict(uid=3, teamid=3)], tickWarDog=[dict(objid=4)],
            beats=[dict(uid=1, tid=2, time=12.31, headshot=1, distance=12345, resid=42)],
            kills=[dict(uid=1, tid=3, time=12.48, bAced=1, resid=42)])
        self.client = Mock()
        self.client.account_manager.game_open_id = "private-hero"
        self.client.parse_replay_data.return_value = dict(reviewStatus=3)
        self.client.get_pubg_replay_data.return_value = dict(dataUrl="private-download",
                                                              configs={"42": {"name": "M24狙击枪"}})
        self.load = self.enter(patch.object(auto_cut, "_load_replay_json", return_value=self.raw))
        self.info = main._extract_wonderful_info(self.client, {"battleId": "game1"}, "role")
        self.settings = deepcopy(super_settings.DEFAULTS)
        self.settings["classic"].update(enabled=True, rules=["headshot", "weapon", "distance", "ace"],
                                         weapons="M24", distance=100, human_only=True)
        super_settings.save_settings(self.settings)
        self.file = self.folder / f"clip_{self.start}_17_mixed.mp4"
        self.file.write_bytes(b"clip")
        self.seg = dict(start=0, duration=17, events=self.info["events"], file=self.file.name)

    def archive(self, *matches, **opts):
        return catalog.archive_clips(self.folder, [self.seg], [self.info, *matches], self.start, local=True, **opts)

    def test_only_rendered_matches_saved_and_can_be_retagged_offline(self):
        self.archive(dict(battle_id="discarded", _camp=b"{}"))
        saved = list((self.folder / "camp_matches").glob("*.json"))
        self.assertEqual(["match_game1.json"], [p.name for p in saved])
        raw = saved[0].read_text(encoding="utf8")
        self.assertNotIn("private-", raw)
        self.assertEqual(json.loads(raw)["replay"]["beats"], self.raw["beats"])
        self.load.assert_called_once()
        self.load.side_effect = AssertionError("Re-download")
        result = catalog.catalog(self.folder, write=True)
        self.assertEqual((result["events"], result["highlights"]), (1, 1))
        clip = result["clips"][0]
        self.assertEqual(clip["target"], "mixed")
        self.assertEqual(clip["moments"][0]["tags"], ["爆头击倒", "指定武器 · M24", "远距离击倒 123.45 米"])
        self.assertIn("00:12 ", result["description"])
        self.assertIn("人机", clip["details"])
        self.settings["classic"].update(human_only=False, rules=["ace", "headshot"])
        super_settings.save_settings(self.settings)
        revised = catalog.catalog(self.folder)
        self.assertEqual(revised["events"], 2)
        self.assertIn("爆头击倒 / 团灭标记", revised["description"])
        self.assertEqual(revised["description"].count("00:12"), 1)
        self.assertNotIn("123.45", (self.folder / catalog.DESCRIPTION).read_text(encoding="utf-8-sig"))

    def test_hud_precedes_camp_clock_and_merge_uses_actual_visible_frames(self):
        self.info["events"][0]["hud_time"] = 12.9
        self.archive()
        first = self.folder / f"clip_{self.start-30}_17.mp4"
        first.write_bytes(b"previous")
        movie = self.folder / "clips_all.mp4"
        movie.write_bytes(b"first edit")
        result = catalog.catalog(self.folder, movie=movie, timing={first.name: (0, 17.4), self.file.name: (.1, 17)})
        self.assertEqual(result["clips"][0]["target"], "unknown")
        self.assertEqual(result["clips"][1]["start"], "00:17")
        self.assertIn("00:30 ", result["description"])
        self.assertEqual(catalog.movie_description(movie), result["description"])
        movie.write_bytes(b"unrelated cut")
        self.assertEqual(catalog.movie_description(movie), "")
        self.assertEqual(catalog.movie_description(self.file), "")

    def test_unchanged_super_cut_keeps_original_selected_categories(self):
        self.seg["events"] = [dict(self.info["events"][0], categories={"streak": "不死 5 连杀"})]
        self.archive(mode="super")
        self.assertIn("不死 5 连杀", catalog.catalog(self.folder)["description"])
        self.assertNotIn("爆头", catalog.catalog(self.folder)["description"])

    def test_legacy_war_dog_bridges_but_does_not_add_a_player(self):
        self.raw["kills"] = [dict(uid=1, tid=4, time=24), dict(uid=1, tid=2, time=37)]
        info = main._extract_wonderful_info(self.client, {"battleId": "old"}, "role")
        found = dict(catalog._historical_ranges(info, info["events"], self.start - 60, self.start + 90, "all"))
        self.assertEqual(len(found[self.start, 42]["events"]), 2)
        self.assertTrue(all(e["target_is_ai"] is False for e in found[self.start, 42]["events"]))

    def test_replaced_clip_does_not_inherit_previous_tags(self):
        self.archive()
        self.file.write_bytes(b"replacement")
        with patch.object(catalog, "_visible_time", return_value=(0, 17)):
            changed = catalog.catalog(self.folder)
        self.assertEqual(changed["description"], "")
        self.assertEqual(changed["missing"], 1)

    def test_stamps_and_clock_consensus(self):
        self.assertEqual(catalog.stamp(3601.4), "01:00:01")
        self.assertEqual(catalog.stamp(59.999), "00:59")
        self.assertEqual(replay_clock.consensus([2.3, 2.8, 2.7, -1.8]), 2.7)
        self.assertIsNone(replay_clock.consensus([1, 3, 1, 3]))
        self.assertIsNone(replay_clock.consensus([2, 2.1]))

    def test_legacy_labels_require_evidence(self):
        self.assertEqual(catalog._target([], "clip_123_17.mp4"), "unknown")
        self.assertEqual(catalog._target([], "clip_123_17_人机.mp4"), "bot")
        self.assertEqual(catalog._target([dict(target_is_ai=False), dict(reasons=["复活"])], ""), "human")
        self.assertEqual(catalog._target([dict(mixed=True)], ""), "mixed")
        self.assertEqual(catalog._target([dict(reasons=["复活"])], ""), "action")

    def test_old_local_plan_does_not_shift_hud_to_rounded_camp_time(self):
        self.client.account_manager.role_list = [{"openid": "private-hero", "roleId": 1}]
        old = dict(self.info["events"][0], hud_time=13.95)
        old["event_ts"] = str(datetime.fromtimestamp(self.start + 12))
        plan = dict(start_time=self.start, segments=[dict(self.seg, events=[old])])
        catalog._save(self.folder / "local_plan.json", plan)
        self.assertEqual(catalog.catalog(self.folder)["clips"][0]["target"], "human")
        with patch.object(main, "g4p_login", return_value=self.client), \
                patch.object(main, "_collect_battles_in_windows", return_value=[dict(battleId="game1")]):
            self.assertEqual(catalog.backfill(self.folder, ["account"]), 1)
        result = catalog.catalog(self.folder)
        self.assertIn("00:13 ", result["description"])
        self.assertEqual(result["missing"], 0)
