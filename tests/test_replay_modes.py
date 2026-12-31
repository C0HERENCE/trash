"""离线核对回放下载、网页和一条龙入口，不访问账号、不投稿、不关机。"""
import asyncio
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

import httpx

import all_in_one as menu
import auto_cut
import concat_clips
import main


class ReplayModeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.enter(patch("builtins.print"))
        self.enter(patch.object(main, "tqdm", side_effect=lambda items, **kwargs: items))
        self.root = Path(self.enter(tempfile.TemporaryDirectory()))
        self.enter(patch.object(main, "CLIP_ROOT", self.root))
        self.cookie = self.enter(patch.object(main, "_ensure_cookie", return_value="test"))
        self.enter(patch.object(main, "list_account_paths", return_value=["test"]))
        self.client = Mock()
        self.client.account_manager.role_list = [
            dict(roleId=n, roleName="测试", areaName="区", serverName="服", openid=f"id{n}") for n in (1, 2)]
        self.enter(patch.object(main, "g4p_login", return_value=self.client))
        self.start = 1700000000
        self.key = "123456789012345678"
        self.replays = [dict(live_key=int(self.key), start_time=self.start, end_time=self.start+100),
                        dict(live_key="2", start_time=self.start+45, end_time=self.start+75)]
        self.enter(patch.object(main, "_fetch_bili_replays", return_value=self.replays))
        self.enter(patch.object(main, "get_streams", side_effect=lambda r: [dict(r, stream="test")]))
        self.role_ids = []

        def fetch_page(*, role_id, **kwargs):
            self.role_ids.append(self.client.account_manager.game_open_id)
            rows = [dict(battleId="b", startime=self.start)] if role_id == 1 else []
            return {"list": rows, "hasMore": 0}

        self.client.get_battle_mode_tabs.return_value = [
            dict(tabName="计分", tabIndex=1, modeList=[dict(name="全部", mode="101")])]
        self.client.get_pubg_battle_list.side_effect = fetch_page
        self.client.parse_replay_data.return_value = dict(reviewStatus=3)
        self.client.get_pubg_replay_data.return_value = dict(
            dataUrl="test", areas=[], configs={},
            baseInfo=dict(modeName="度假岛", playTime="21:30", teamRank=1, teamCount=8))

        def event(t, target):
            return dict(uid=1, tid=target, time=t, resid=101)

        raw = dict(base=dict(startTime=self.start),
                   players=[dict(uid=1, openid="id1", teamid=1), dict(uid=2, name="对手", teamid=2)],
                   aiPlayers=[dict(uid=3, teamid=3)], tickWarDog=[dict(objid=4)],
                   beats=[event(20, 2), event(60, 3)], kills=[event(22, 2), event(26, 3),
                          event(39, 4), event(40, 999), event(90, 2)])
        self.enter(patch.object(auto_cut, "_load_replay_json", return_value=raw))
        self.enter(patch.object(main, "_clip_is_complete", return_value=False))
        self.cut = self.enter(patch.object(main, "cut_hls_segment", side_effect=self.export))

    @staticmethod
    def export(stream, *, start, duration, output_path):
        Path(output_path).touch()

    def request(self, path, payload=None):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as api:
                return await api.get(path) if payload is None else await api.post(path, json=payload)
        return asyncio.run(run())

    def test_parallel_export_preserves_order_and_reuses_clips(self):
        second_finished = threading.Event()
        finished = []
        updates = []

        def export(stream, *, start, duration, output_path):
            if start == 8:
                if not second_finished.wait(3):
                    raise AssertionError("second clip did not run in parallel")
            Path(output_path).write_bytes(b"complete")
            finished.append(start)
            if start == 48:
                second_finished.set()

        self.cut.side_effect = export
        run = main.run_highlight_pipeline(False, [self.key], "all", download_workers=2,
                                          progress=lambda key, index, total: updates.append((index, total)))
        self.assertEqual(finished[0], 48)
        self.assertEqual(updates, [(0, 3), (1, 3), (2, 3), (3, 3)])
        self.assertEqual(run["failed_messages"], [])
        self.assertEqual([Path(p).name for p in run["clip_files"]],
                         ["clip_1700000008_23_mixed.mp4", "clip_1700000048_17_bot.mp4", "clip_1700000078_17_human.mp4"])
        self.cut.reset_mock()
        with patch.object(main, "_clip_is_complete", return_value=True):
            again = main.run_highlight_pipeline(False, [self.key], "all", download_workers=3)
        self.cut.assert_not_called()
        self.assertEqual(again["clip_files"], run["clip_files"])

    def test_parallel_failure_isolated_and_cancel_stops_new_work(self):
        def export(stream, *, start, duration, output_path):
            Path(output_path).write_bytes(b"partial")
            if start == 48:
                raise RuntimeError("failed")
        self.cut.side_effect = export
        run = main.run_highlight_pipeline(False, [self.key], "all", download_workers=2)
        self.assertEqual(len(run["failed_messages"]), 1)
        self.assertEqual(len(run["clip_files"]), 2)
        folder = Path(run["clip_files"][0]).parent
        self.assertFalse((folder / "clip_1700000048_17_bot.mp4").exists())
        self.assertFalse(list(folder.glob(".download_*")))
        cancel = threading.Event()
        def stop(*args, **kwargs):
            cancel.set()
            raise InterruptedError()
        with patch.object(main, "_export_highlight_clip", side_effect=stop) as cut:
            with self.assertRaises(InterruptedError):
                main.run_highlight_pipeline(False, [self.key], "all", download_workers=2, cancel=cancel)
            self.assertLessEqual(cut.call_count, 2)

    def test_picker_pages_stop_at_repeats_and_export_older_selection(self):
        rows = [dict(live_key=str(i)) for i in range(20, 40)]
        with patch.object(main, "get_replay_list", return_value=rows) as fetch:
            self.assertEqual(main.replay_pages(rows), rows)
            fetch.assert_called_once()
        with patch.object(main, "_fetch_bili_replays", return_value=rows), \
                patch.object(main, "get_replay_list", return_value=self.replays) as fetch:
            # Only the second page contains this replay.
            result = main.replay_pages(rows, wanted={self.key})
            self.assertEqual(main._select_target_replays(result, [self.key]), [self.replays[0]])
            fetch.assert_called_once_with(page=2, page_size=20)

    def test_per_target_replay_windows(self):
        from clip_labels import ClipTiming
        from all_in_one import _replay_key_from_folder
        timing = ClipTiming((15, 6), (3, 1))
        result = main.run_highlight_pipeline(False, [self.key], "all", timing=timing)["replay_results"][0]
        self.assertEqual([(c.kwargs["start"], c.kwargs["duration"]) for c in self.cut.call_args_list],
                         [(5, 23), (57, 4), (75, 21)])
        self.assertEqual(_replay_key_from_folder(Path(result["output_dir"]).name), self.key)

    def test_human_before_merge_and_all_categories(self):
        human = main.run_highlight_pipeline(False, [self.key], "human")["replay_results"][0]
        self.assertEqual(self.role_ids, ["id1", "id2"])
        self.assertEqual([(c.kwargs["start"], c.kwargs["duration"]) for c in self.cut.call_args_list],
                         [(8, 19), (78, 17)])
        self.assertEqual([Path(p).name for p in human["clip_files"]],
                         ["clip_1700000008_19_human.mp4", "clip_1700000078_17_human.mp4"])
        text = Path(human["timeline_path"]).read_text(encoding="utf-8-sig")
        self.assertIn("Human (knockdowns 1, eliminations 2)", text)
        self.assertIn("01:30.000  00:31.000", text)
        self.assertNotIn("00:26.000", text)
        self.assertNotIn("'bot'", "".join(human["description_chunks"]))
        both = main.run_highlight_pipeline(False, [self.key], "all")["replay_results"][0]
        self.assertNotEqual(human["output_dir"], both["output_dir"])
        self.assertEqual([Path(p).name for p in both["clip_files"]],
                         ["clip_1700000008_23_mixed.mp4", "clip_1700000048_17_bot.mp4", "clip_1700000078_17_human.mp4"])
        report = Path(both["timeline_path"]).read_text(encoding="utf-8-sig")
        self.assertIn("'bot'", "".join(both["description_chunks"]))
        for event in ("Knockdown    Human", "Elimination  Human", "Knockdown    Bot", "Elimination  Bot"):
            self.assertIn(event, report)
        self.assertIn("01:30.000  00:52.000", report)
        self.assertIn("mixed.mp4", report)
        self.assertEqual(text, Path(human["timeline_path"]).read_text(encoding="utf-8-sig"))

    def test_custom_replay_root_archives_each_rendered_match_once(self):
        root = self.root / "自选目录"
        run = main.run_highlight_pipeline(False, [self.key], "human", output_root=root)
        folder = Path(run["replay_results"][0]["output_dir"])
        self.assertEqual(folder.parent, root)
        records = list((folder / "camp_matches").glob("*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["battle_id"], "b")
        index = json.loads((folder / "clip_index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["recording_start"], self.start)
        self.assertEqual(len(index["clips"]), 2)
        self.assertEqual({e["battle_id"] for row in index["clips"].values() for e in row["events"]}, {"b"})

    def test_web_batch_skips_bots_and_defaults_to_all(self):
        self.assertEqual(self.request("/api/replays").json()["replays"][0]["live_key"], self.key)
        data = self.request("/api/run", dict(live_keys=["2", self.key], mode="human")).json()["result"]
        self.assertEqual(data["mode"], "human")
        skip, ok = data["replay_results"]
        self.assertIn("human players", skip["skipped_reason"])
        self.assertEqual(skip["clip_files"], [])
        self.assertFalse((self.root / "2_human_only").exists())
        self.assertEqual(ok["success_count"], 2)
        data = self.request("/api/run", dict(live_keys=["2"])).json()["result"]
        self.assertEqual(data["mode"], "all")
        self.assertTrue(data["clip_files"][0].endswith("_bot.mp4"))

    def test_mixed_segment_across_stream_boundary_keeps_its_label(self):
        streams = [dict(stream="a", start_time=self.start, end_time=self.start+24),
                   dict(stream="b", start_time=self.start+24, end_time=self.start+42)]
        with patch.object(main, "get_streams", return_value=streams), \
                patch.object(main, "concat_mp4_segments", side_effect=lambda parts, out: Path(out).touch()) as join:
            result = main.run_highlight_pipeline(False, [self.key], "all")
        self.assertEqual([(c.args[0], c.kwargs["start"], c.kwargs["duration"]) for c in self.cut.call_args_list],
                         [("a", 8, 16), ("b", 0, 7)])
        join.assert_called_once()
        self.assertEqual([Path(p).name for p in result["clip_files"]], ["clip_1700000008_23_mixed.mp4"])

    def test_invalid_mode_rejected_before_login(self):
        for mode in ("bogus", None, ["human"]):
            self.assertEqual(self.request("/api/run", dict(mode=mode)).status_code, 400)
        self.cookie.assert_not_called()

    def test_selected_historical_replays_use_one_scan_and_skip_unrelated_days(self):
        # 第二场跨过午夜。选择顺序和战绩的倒序不同，中间一天的对局不能进入解析。
        start = int(datetime(2020, 1, 1, 23, 59, 30).timestamp())
        self.replays.append(dict(live_key="old", start_time=start, end_time=start + 100))
        self.replays.append(dict(live_key="empty", start_time=start + 86400, end_time=start + 86500))
        self.client.account_manager.role_list = self.client.account_manager.role_list[:1]
        rows = [dict(battleId="other", startime=self.start+86400),
                dict(battleId="one", startime=self.start),
                dict(battleId="gap", startime=start+2*86400),
                dict(battleId="two", startime=start-1200),
                dict(battleId="early", startime=start-1201)]
        self.client.get_pubg_battle_list.side_effect = None
        self.client.get_pubg_battle_list.return_value = {"list": rows, "hasMore": 1}
        raw = auto_cut._load_replay_json.return_value
        old = dict(raw, base=dict(startTime=start-1200), beats=[],
                   kills=[dict(uid=1, tid=2, time=t, resid=101) for t in (1199, 1245, 1300)])
        auto_cut._load_replay_json.side_effect = [old, raw]
        data = self.request("/api/run", {"live_keys": ["old", "empty", self.key], "mode": "human"}).json()["result"]
        self.assertEqual(data["live_keys"], ["old", "empty", self.key])
        self.assertEqual([r["success_count"] for r in data["replay_results"]], [1, 0, 2])
        self.assertIn("matches", data["replay_results"][1]["skipped_reason"])
        self.assertEqual(Path(data["clip_files"][0]).name, f"clip_{start+33}_17_human.mp4")
        self.assertEqual([c.kwargs["battleId"] for c in self.client.parse_replay_data.call_args_list], ["two", "one"])
        self.client.get_pubg_battle_list.assert_called_once()

    def test_no_matching_battles_skips_without_requesting_video_streams(self):
        self.client.get_pubg_battle_list.side_effect = None
        self.client.get_pubg_battle_list.return_value = {"list": [], "hasMore": 0}
        data = main.run_highlight_pipeline(False, [self.key])
        self.assertEqual(data["success_count"], 0)
        self.assertIn("matches", data["replay_results"][0]["skipped_reason"])
        main.get_streams.assert_not_called()
        self.client.parse_replay_data.assert_not_called()
        self.cut.assert_not_called()

    def test_invalid_or_missing_replay_does_not_query_camp(self):
        self.replays.append(dict(live_key="broken", start_time=self.start, end_time=0))
        for live_key in ("missing", "broken"):
            with self.assertRaises(main.HighlightPipelineError):
                main.run_highlight_pipeline(False, [live_key])
        main.g4p_login.assert_not_called()
        self.client.get_pubg_battle_list.assert_not_called()

    def test_events_in_a_stream_gap_or_outside_replay_are_not_selected(self):
        streams = [dict(stream="a", start_time=self.start+10, end_time=self.start+40),
                   dict(stream="b", start_time=self.start+70, end_time=self.start+120)]
        raw = auto_cut._load_replay_json.return_value
        raw["kills"].extend(dict(uid=1, tid=2, time=t, resid=101) for t in (5, 100, 110))
        with patch.object(main, "get_streams", return_value=streams):
            result = main.run_highlight_pipeline(False, [self.key])
        self.assertEqual([Path(p).name for p in result["clip_files"]],
                         ["clip_1700000010_21_mixed.mp4", "clip_1700000078_17_human.mp4"])
        self.assertEqual([(c.args[0], c.kwargs["start"]) for c in self.cut.call_args_list], [("a", 0), ("b", 8)])

    def test_manifest_ignores_leftovers_and_reuses_cached_files(self):
        first = main.run_highlight_pipeline(False, [self.key], "human")
        folder = Path(first["replay_results"][0]["output_dir"])
        (folder / "clip_123_4_人机.mp4").touch()
        (folder / "clip_123_4.mp4").touch()
        self.cut.reset_mock()
        with patch.object(main, "_clip_is_complete", return_value=True):
            second = main.run_highlight_pipeline(False, [self.key], "human")
        self.cut.assert_not_called()
        self.assertEqual(first, second)
        self.assertEqual([str(f) for f in concat_clips.collect_clips(folder)[0]], first["clip_files"])
        (folder / "replay_clips.json").write_text(json.dumps(["clip_999_4.mp4"]), encoding="utf-8")
        with self.assertRaises(ValueError):
            concat_clips.collect_clips(folder)
        self.assertEqual(concat_clips.sort_key(Path("clip_123_4.mp4"))[:2], (123, 4))

    def test_partial_download_or_no_human_never_uses_previous_merge(self):
        for name in ("2", self.key):
            folder = self.root / f"{name}_human_only"
            folder.mkdir()
            (folder / "clips_all.mp4").touch()
        def interrupted(stream, **kwargs):
            if kwargs["start"] == 8:
                raise OSError("中断")
            self.export(stream, **kwargs)
        self.cut.side_effect = interrupted
        with patch.object(menu, "_run_concat") as concat, patch.object(menu, "_upload_video_path") as upload, \
                patch.object(menu.alert, "send_alert") as alert, patch.object(menu, "_load_template", return_value={}):
            self.assertEqual(menu._run_all_in_one_for_replays(["2"], "human"), 1)
            self.assertEqual(menu._run_all_in_one_for_replays([self.key], "human"), 1)
            concat.assert_not_called()
            upload.assert_not_called()
            alert.assert_not_called()
        report = (folder / "highlight_timeline.txt").read_text(encoding="utf-8-sig")
        self.assertIn("01:30.000  00:12.000", report)
        self.assertNotIn("00:20.000", report)

    def test_menu_routes_and_shutdown_cancellation(self):
        path = self.root / "mode.json"
        self.enter(patch.object(menu, "CLIP_MODE_PATH", path))
        self.enter(patch.object(menu, "do_login"))
        self.enter(patch.object(menu, "do_merge"))
        self.enter(patch.object(menu, "do_super_settings"))
        self.enter(patch.object(menu, "_choose_replays", return_value=[self.key]))
        self.enter(patch.object(menu.bili_login, "main", return_value=0))
        self.enter(patch.object(menu, "_get_latest_replay_key", return_value=self.key))
        self.enter(patch.object(menu, "_get_recent_replay_keys", return_value=["2", self.key]))
        self.enter(patch.object(menu, "_prompt_recent_replay_count", return_value=2))
        shutdown = self.enter(patch.object(menu, "_schedule_shutdown"))
        upload = self.enter(patch.object(menu, "_upload_video_path"))
        pipeline = self.enter(patch.object(menu, "run_highlight_pipeline", return_value={
            "success_count": 0, "failed_messages": [], "replay_results": [{"skipped_reason": "无活人"}]}))
        self.enter(patch.object(menu, "_load_template", return_value={}))
        for choice, mode in (("1", "human"), ("2", "all"), ("3", "super")):
            # 11 保存后立即回到主菜单，之后的每个入口都沿用相同模式。
            choices = ["11", choice, "2", "5", "6", "7", "8", "0"]
            with self.subTest(mode=mode), patch.object(menu, "_prompt", side_effect=choices) as prompt:
                pipeline.reset_mock()
                self.assertEqual(menu.main(), 0)
                self.assertEqual(prompt.call_count, len(choices))
                self.assertEqual(json.loads(path.read_text(encoding="utf-8-sig")), {"mode": mode})
                single = call(show_progress=True, selected_live_keys=[self.key], mode=mode)
                recent = call(show_progress=True, selected_live_keys=["2", self.key], mode=mode)
                self.assertEqual(pipeline.call_args_list, [single, single, single, recent, recent])
        shutdown.assert_not_called()
        upload.assert_not_called()

    def test_recent_replays_select_newest_n_then_process_oldest_first(self):
        replays = [dict(live_key=n, start_time=self.start + n) for n in (4, 3, 2, 1)]
        self.enter(patch.object(menu, "_ensure_bili_credential", return_value=object()))
        self.enter(patch.object(menu, "cookie_str_from_credential", return_value="test"))
        self.enter(patch.object(menu, "init"))
        self.enter(patch.object(menu, "get_replay_list", return_value=replays))
        keys = menu._get_recent_replay_keys(3)
        self.assertEqual(keys, ["2", "3", "4"])
        self.assertEqual([r["live_key"] for r in main._select_target_replays(replays, keys)], [2, 3, 4])
        self.assertEqual(menu._get_recent_replay_keys(1), ["4"])
        self.assertEqual(menu._get_recent_replay_keys(8), ["1", "2", "3", "4"])
        self.assertEqual(menu._get_latest_replay_key(), "4")

    def test_auto_merge_only_selected_mode_and_preserve_replay_date(self):
        def merge(folder):
            (folder / "clips_all.mp4").touch()
            return True
        self.enter(patch.object(menu, "_load_template", return_value={}))
        self.enter(patch.object(menu, "_cleanup_concat_artifacts"))
        self.enter(patch.object(menu.alert, "send_alert"))
        stamp = self.enter(patch.object(menu, "_get_replay_start_time_by_live_key", return_value=self.start))
        upload = self.enter(patch.object(menu, "_upload_video_path", return_value=0))
        with patch.object(menu, "_run_concat", side_effect=merge) as concat:
            self.assertEqual(menu._run_all_in_one_for_replays(["2", self.key], "human"), 0)
            folder = self.root / f"{self.key}_human_only"
            concat.assert_called_once_with(folder)
            stamp.assert_called_once_with(self.key)
            upload.assert_called_once_with(folder / "clips_all.mp4", {}, replay_start_time=self.start)
        for suffix in ("", "_all", "_human_only", "_都剪辑", "_只剪活人"):
            self.assertEqual(menu._replay_key_from_folder(self.key + suffix), self.key)
        self.assertIsNone(menu._replay_key_from_folder("123_001"))

    def test_manual_upload_recognizes_new_and_legacy_folders(self):
        for name in (self.key + "_都剪辑", "100_只剪活人", "99", "123_001"):
            folder = self.root / name
            folder.mkdir()
            (folder / "clips_all.mp4").touch()
        with patch.object(menu, "Path", return_value=self.root), patch.object(menu, "_prompt", return_value="1"), \
                patch.object(menu, "_load_template", return_value={}), \
                patch.object(menu, "_get_replay_start_time_by_live_key", return_value=self.start) as lookup, \
                patch.object(menu, "_upload_video_path", return_value=0) as upload:
            self.assertEqual([p.parent.name for p in menu._find_merged_candidates()],
                             [self.key + "_都剪辑", "100_只剪活人", "99"])
            self.assertEqual(menu.do_upload(), 0)
            lookup.assert_called_once_with(self.key)
            upload.assert_called_once_with(self.root / (self.key + "_都剪辑") / "clips_all.mp4", {},
                                           replay_start_time=self.start)
