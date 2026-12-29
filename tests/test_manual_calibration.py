"""选项 10 手动校准，使用离线营地回放，不访问账号或投稿。"""
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import auto_cut
import local_media as media
import local_video as local
from super_settings import DEFAULTS


class ManualCalibrationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        enter(patch("builtins.print"))
        self.source = Path(enter(tempfile.TemporaryDirectory())) / "中途开录.mp4"
        self.source.write_bytes(b"source")
        self.start = 1700000000
        self.battle = dict(battleId="game", startime=self.start, killingCount=6, survivalTime="10:00")
        self.raw = dict(
            base=dict(startTime=self.start),
            players=[dict(uid=1, openid="me", teamid=1), dict(uid=2, teamid=2, name="敌人")],
            aiPlayers=[dict(uid=3, teamid=2)],
            beats=[dict(uid=1, tid=3, time=338.5)],
            kills=[dict(uid=1, tid=tid, time=t) for tid, t in
                   [(2, 112), (2, 113), (2, 314), (2, 326), (2, 355.125), (3, 339.704559)]])
        self.client = Mock()
        self.client.account_manager.role_list = [dict(roleId=1, roleName="甲", openid="me")]
        self.client.parse_replay_data.return_value = dict(reviewStatus=3)
        self.client.get_pubg_replay_data.return_value = dict(dataUrl="sample")
        enter(patch.object(auto_cut, "_load_replay_json", return_value=self.raw))
        enter(patch.object(local, "list_account_paths", return_value=["test"]))
        enter(patch.object(local, "_camp_client", return_value=self.client))
        self.fetch = enter(patch.object(local, "_collect_battles_in_windows", return_value=[self.battle]))
        enter(patch.object(media, "_probe", return_value=({"duration": "40"}, {"index": 0}, None)))
        enter(patch.object(media, "_read_keys", return_value=(list(range(41)), {}, [1, 100])))
        enter(patch.object(media, "_clock", side_effect=AssertionError("不应推算文件时间")))
        enter(patch.object(local, "match_by_intervals", side_effect=AssertionError("不应按间隔校时")))
        enter(patch.object(media, "_counter_changes", side_effect=AssertionError("不应读取画面计数")))
        self.rec = media.inspect_recording(self.source, manual=True)

    def test_fifth_kill_is_bot_but_calibrates_human_only(self):
        with patch("builtins.input", side_effect=["1", "7.316", "5"]):
            matches = local.camp_matches(self.rec)
        self.assertAlmostEqual(self.rec.start, self.start + 332.388559, places=5)
        self.assertEqual(self.fetch.call_args.args[1][0][0], 0)
        self.client.get_pubg_replay_data.assert_called_once_with("game")
        clips = media.align_events(self.rec, matches)
        self.assertEqual([e["offset"] for s in clips for e in s["events"]], [338.5, 339.704559, 355.125])
        human = media.align_events(self.rec, matches, mode="human")
        self.assertEqual([e["offset"] for s in human for e in s["events"]], [355.125])
        self.assertEqual((human[0]["start"], human[0]["end"]), (10, 28))

    def test_one_team_elimination_at_zero_and_invalid_input(self):
        self.battle.update(_team=True, killingCount=1)
        self.raw.update(beats=[], kills=[dict(uid=1, tid=2, time=10.123, headshot=1, cid=1)])
        settings = dict(classic=dict(DEFAULTS["classic"], enabled=False),
                        team=dict(DEFAULTS["team"], enabled=True, rules=["headshot"]))
        answers = ["2", "1", "bad", "-1", "NaN", "inf", "40", "0", "0", "2", "1"]
        with patch("builtins.input", side_effect=answers) as prompt:
            matches = local.camp_matches(self.rec, settings=settings)
        self.assertEqual(prompt.call_count, len(answers))
        self.assertTrue(self.fetch.call_args.kwargs["include_team"])
        self.assertFalse(self.fetch.call_args.kwargs["include_classic"])
        clips = media.align_events(self.rec, matches, mode="super", settings=settings)
        self.assertEqual(clips[0]["start"], 0)
        self.assertEqual(clips[0]["events"][0]["reasons"], ["直接爆头淘汰"])

    def test_selection_keeps_only_chosen_role_and_later_battle(self):
        self.client.account_manager.role_list.append(dict(roleId=2, roleName="乙", openid="other"))
        other = dict(self.battle, battleId="other", startime=self.start - 1)
        later = dict(self.battle, battleId="next", startime=self.start + 610)
        self.fetch.side_effect = [[self.battle, later], [other]]
        self.rec.duration = 800
        second = dict(self.raw, base=dict(startTime=later["startime"]))
        with patch.object(auto_cut, "_load_replay_json", side_effect=[self.raw, second]), \
                patch("builtins.input", side_effect=["2", "7.316", "5"]):
            matches = local.camp_matches(self.rec)
        self.assertEqual([m["battle_id"] for m in matches], ["game", "next"])
        self.assertEqual(self.client.account_manager.game_open_id, "me")

    def test_cancel_does_not_render_or_submit(self):
        upload = Mock()
        with patch.object(local, "render") as render, patch.object(local, "LocalSubmission") as job:
            for answers in (["0"], ["1", ""], ["1", "7", ""]):
                with patch("builtins.input", side_effect=answers):
                    self.assertEqual(local.run(self.source, {}, upload, manual=True), 0)
        render.assert_not_called()
        job.assert_not_called()
        upload.assert_not_called()

    def test_manual_cache_is_separate_and_reusable(self):
        def render(rec, segments, folder):
            target = folder / "clips_all.mp4"
            target.write_bytes(b"edited")
            return target

        template = dict(cover_path=self.source, tags=["FPS"])
        upload = Mock(return_value=0)
        auto = self.source.with_suffix("")
        auto.mkdir()
        local._write(auto / "bilibili_receipt.json", dict(bvid="old", source_sha256=local._sha256(self.source)))
        with patch.object(local, "render", side_effect=render) as cut, patch.object(local, "LocalSubmission"):
            for seconds in ("7.316", "7.3160", "8"):
                with patch("builtins.input", side_effect=["1", seconds, "5"]):
                    self.assertEqual(local.run(self.source, template, upload, manual=True), 0)
        self.assertEqual(cut.call_count, 2)
        first, same, changed = [call.args[0].parent for call in upload.call_args_list]
        self.assertEqual(first, same)
        self.assertNotEqual(first, changed)
        self.assertNotEqual(first, auto)
        plan = local._read(first / "local_plan.json")
        self.assertEqual(plan["calibration"], dict(role_id="1", battle_id="game", video_seconds=7.316, kill_number=5))
        self.assertIn("00:07.316", (first / "highlight_timeline.txt").read_text(encoding="utf-8-sig"))
