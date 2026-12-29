"""离线回归测试。不会打开窗口、访问账号、投稿或执行关机。"""
import asyncio
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import all_in_one as menu
import local_media as media
import local_video as local


class LocalVideoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / "录像 001.mp4"
        self.source.write_bytes(b"test")
        self.plan = dict(start_time=1700000000, duration=45, source_sha256="a", sha256="b")
        output = redirect_stdout(StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def test_menu_routes(self):
        functions = ("do_login", "do_download", "do_merge", "do_upload", "do_all_in_one",
                     "do_all_in_one", "do_all_in_one_recent", "do_all_in_one_recent",
                     "do_cleanup", "do_local_video")
        for i, name in enumerate(functions, 1):
            actions = {func: Mock(return_value=0) for func in functions}
            with self.subTest(i=i), patch.multiple(menu, **actions), \
                    patch.object(menu, "CLIP_MODE_PATH", self.folder / "mode.json"), \
                    patch.object(menu, "_prompt", side_effect=[str(i), "0"]), \
                    patch.object(menu, "_schedule_shutdown") as shutdown:
                self.assertEqual(menu.main(), 0)
                if i in (2, 5, 6, 7, 8, 10):
                    actions[name].assert_called_once_with("all")
                else:
                    actions[name].assert_called_once_with()
                self.assertEqual(sum(action.call_count for action in actions.values()), 1)
                if i in (6, 8):
                    shutdown.assert_called_once_with(180)
                else:
                    shutdown.assert_not_called()

    def test_cancel(self):
        with patch("tkinter.filedialog.askopenfilename", return_value=""), patch.object(local, "run") as run, \
                patch.object(menu, "_prompt") as prompt:
            self.assertEqual(menu.do_local_video("all"), 0)
            prompt.assert_not_called()
            run.assert_not_called()

    def test_clock_priority_and_discontinuity(self):
        sidecar = self.source.with_suffix(".timing.json")
        local._write(sidecar, dict(duration_ms=12000, anchors=[{"ms": 500, "sei": 1700000045500}]))
        self.assertEqual(media._clock(self.source, {}, {}, 12, [1700000000.1, 1700000000.2])[0], 1700000000)
        self.assertEqual(media._clock(self.source, {}, {}, 12, [])[0], 1700000045)
        with self.assertRaises(ValueError):
            media._clock(self.source, {}, {}, 12, [1700000000, 1700000010])
        with self.assertRaises(ValueError):
            media._clock(self.source, {}, {}, 99, [])

    def test_two_kills_in_one_second_and_out_of_range(self):
        rec = media.Recording(self.source, 90, {}, False, list(range(0, 90, 2)), {},
                              1700000000, "直播内嵌时间")
        def event(t, kind):
            return dict(type=kind, event_ts=datetime.fromtimestamp(rec.start + t), offset=t)
        events = [event(-10, "淘汰"), event(16, "击倒"), event(20, "淘汰"), event(20, "淘汰"),
                  event(72, "击倒"), event(100, "淘汰")]
        match = dict(start_time=rec.start, start_time_text="11-14 10:00", events=events)
        with patch.object(media, "_counter_changes", return_value=[(20.4, 90), (19.9, 80)]):
            segments = media.align_events(rec, [match])
        self.assertEqual([(s["start"], s["end"]) for s in segments], [(4, 26), (60, 78)])
        self.assertEqual([e["hud_time"] for e in segments[0]["events"][1:]], [19.9, 20.4])
        self.assertEqual(segments[1]["edited_start"], 22)

    def test_weak_clock_without_visual_match_stops(self):
        rec = media.Recording(self.source, 90, {}, False, [0], {}, 1700000000, "文件时间估算")
        match = dict(events=[dict(type="淘汰", event_ts=datetime.fromtimestamp(rec.start + 10))])
        with patch.object(media, "_counter_changes", return_value=[]), self.assertRaises(ValueError):
            media.align_events(rec, [match])

    def test_same_name_and_already_uploaded(self):
        folder = self.source.with_suffix("")
        folder.mkdir()
        key = local._sha256(self.source)
        local._write(folder / "bilibili_receipt.json", dict(source_sha256=key, bvid="test"))
        with patch.object(local, "_prepare") as prepare:
            upload = Mock()
            self.assertEqual(local.run(self.source, {}, upload), 0)
            upload.assert_not_called()
            prepare.assert_not_called()
        self.assertNotEqual(local._output_folder(self.source, "different"), folder)

    def test_camp_uses_video_time_and_role_openid(self):
        role = dict(roleName="R", roleId=2, openid="second")
        client = SimpleNamespace(account_manager=SimpleNamespace(role_list=[role], game_open_id="first"))
        rec = SimpleNamespace(start=1700000000, duration=80, clock="直播内嵌时间")
        battle = dict(startime=rec.start-5, battleId="match", survivalTime="01:00", killingCount=1)
        detail = dict(events=[dict(type="淘汰", event_ts=datetime.fromtimestamp(rec.start+25))])
        with patch.object(local, "list_account_paths", return_value=["test"]), \
                patch.object(local, "_camp_client", return_value=client), \
                patch.object(local, "_collect_recent_battles", return_value=[battle, battle]) as fetch, \
                patch.object(local, "_extract_wonderful_info", return_value=detail) as extract:
            self.assertEqual(len(local.camp_matches(rec)), 1)
            fetch.assert_called_once_with(client, rec.start + rec.duration + 10, 2)
            self.assertEqual(client.account_manager.game_open_id, "second")
            extract.assert_called_once_with(client, battle, 2)

    def test_mode_isolates_old_receipt_and_verified_upload(self):
        key = local._sha256(self.source)
        old = self.source.with_suffix("")
        old.mkdir()
        local._write(old / "bilibili_receipt.json", dict(source_sha256=key, bvid="old"))
        human = local._output_folder(self.source, key, mode="human")
        self.assertNotEqual(human, old)
        human.mkdir()
        merged = human / "clips_all.mp4"
        merged.write_bytes(b"human cut")
        plan = dict(self.plan, mode="human", source_sha256=key, sha256=local._sha256(merged))
        local._write(human / "local_plan.json", plan)
        upload = Mock(return_value=0)
        template = dict(cover_path=str(self.source), tags=["FPS"])
        with patch.object(local, "_credential", return_value=object()), \
                patch.object(local, "_archives", return_value=[]), patch.object(local, "_prepare") as prepare:
            self.assertEqual(local.run(self.source, template, upload, mode="human"), 0)
            upload.assert_called_once()
            self.assertEqual(upload.call_args.args[0], merged)
            job = upload.call_args.kwargs["local_job"]
            job.before_submit([dict(videos=[dict(cid=101)])])
            self.assertEqual(local._read(job.pending)["mode"], "human")
            self.assertEqual(local.run(self.source, template, upload, mode="all"), 0)
            self.assertTrue(job.pending.exists())
            job.save(dict(bvid="human", aid=42))
            self.assertEqual(local._read(job.receipt)["mode"], "human")
            self.assertEqual(local._read(old / "bilibili_receipt.json")["bvid"], "old")
            self.assertEqual(local.run(self.source, template, upload, mode="human"), 0)
            upload.assert_called_once()
            prepare.assert_not_called()

    def test_cross_mode_cache_is_not_reused(self):
        key = local._sha256(self.source)
        for mode in ("all", "human"):
            local._output_folder(self.source, key, mode=mode).mkdir()
        old = local._output_folder(self.source, key)
        human = local._output_folder(self.source, key, mode="human")
        self.assertNotEqual(old, human)
        self.assertIn(key[:10], human.name)
        human.mkdir()
        local._write(human / "local_plan.json", dict(self.plan, source_sha256=key, mode="human"))
        local._write(human / "submit_pending.json", dict(cid=11, mode="all"))
        with patch.object(local, "_credential") as cred, self.assertRaisesRegex(ValueError, "mode"):
            local.run(self.source, {}, Mock(), mode="human")
        cred.assert_not_called()

    def test_no_human_event_stops_before_render_or_submission(self):
        rec = media.Recording(self.source, 90, {}, False, [0], {}, 1700000000, "录制时间索引")
        events = [dict(type="击倒", target_is_ai=True, event_ts=datetime.fromtimestamp(rec.start+12))]
        upload = Mock()
        with patch.object(local, "inspect_recording", return_value=rec), \
                patch.object(local, "camp_matches", return_value=[dict(events=events)]), \
                patch.object(local, "render") as render, patch.object(local, "_credential") as cred, \
                self.assertRaisesRegex(ValueError, "human players"):
            local.run(self.source, dict(cover_path=str(self.source), tags=["FPS"]), upload, mode="human")
        render.assert_not_called()
        cred.assert_not_called()
        upload.assert_not_called()
        self.assertFalse(local._output_folder(self.source, local._sha256(self.source), mode="human").exists())

    def test_match_without_wall_clock_rejects_ambiguous_games(self):
        markers = [14, 23, 75, 128, 282, 345, 687]
        epochs = [1700000000 + t for t in markers]
        self.assertEqual(media._unique_origin(markers, epochs), 1700000000)
        self.assertIsNone(media._unique_origin(markers, epochs + [t+1200 for t in epochs]))
        self.assertIsNone(media._unique_origin(markers[:3], epochs))

    def test_no_battle_no_upload(self):
        upload = Mock()
        with patch.object(local, "inspect_recording",
                          return_value=SimpleNamespace(start=1700000000, duration=80, clock="test")), \
                patch.object(local, "list_account_paths", return_value=["test"]), \
                patch.object(local, "_camp_client", return_value=SimpleNamespace(
                    account_manager=SimpleNamespace(role_list=[]))), \
                self.assertRaisesRegex(ValueError, "No matching"):
            local.run(self.source, dict(cover_path=self.source, tags=["FPS"]), upload)
        upload.assert_not_called()
        self.assertFalse(self.source.with_suffix("").exists())

    def job(self):
        with patch.object(local, "_credential", return_value=object()):
            return local.LocalSubmission(self.folder, self.plan)

    def test_ambiguous_submission_checked_by_cid(self):
        job = self.job()
        job.before_submit([dict(videos=[dict(cid=101)])])
        other = {"Archive": dict(aid=2, bvid="other", duration=45), "cid_list": [102]}
        with patch.object(local, "_archives", return_value=[other]), self.assertRaisesRegex(ValueError, "receipt"):
            job.ready()
        row = {"Archive": dict(aid=1, bvid="test", duration=45), "cid_list": [101]}
        with patch.object(local, "_archives", return_value=[other, row]):
            self.assertFalse(job.ready())
        self.assertEqual(local._read(job.receipt)["cid"], 101)
        self.assertEqual(local._read(job.receipt)["bvid"], "test")
        self.assertFalse(job.pending.exists())

    def test_archive_duplicate_and_distinct_recordings(self):
        job = self.job()
        row = {"Archive": dict(aid=1, bvid="test", duration=45)}
        with patch.object(local, "_archives", return_value=[row]):
            self.assertFalse(job.ready())
            self.assertFalse(job.receipt.exists())
            row["Archive"]["duration"] = 120
            self.assertTrue(job.ready())

    def test_reuse_only_verified_video(self):
        folder = self.source.with_suffix("")
        folder.mkdir()
        merged = folder / "clips_all.mp4"
        merged.write_bytes(b"valid output")
        self.plan.update(source_sha256=local._sha256(self.source), sha256=local._sha256(merged))
        local._write(folder / "local_plan.json", self.plan)
        upload = Mock(return_value=0)
        template = dict(cover_path=str(self.source), tags=["FPS"])
        with patch.object(local, "_credential", return_value=object()), \
                patch.object(local, "_archives", return_value=[]), patch.object(local, "_prepare") as prepare:
            self.assertEqual(local.run(self.source, template, upload), 0)
            self.assertEqual(upload.call_args.args[0], merged)
            self.assertEqual(upload.call_args.kwargs["replay_start_time"], self.plan["start_time"])
            merged.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                local.run(self.source, template, upload)
            upload.assert_called_once()
            prepare.assert_not_called()

    def test_post_submit_timeout_does_not_switch_lines(self):
        job = self.job()
        with patch.object(menu, "sync", asyncio.run), \
                patch.object(menu.video_uploader, "VideoMeta", return_value=Mock()), \
                patch.object(menu.video_uploader, "VideoUploader") as make:
            async def start():
                callback = make.return_value.add_event_listener.call_args.args[1]
                callback(dict(name="PRE_SUBMIT", data=[dict(videos=[dict(cid=123)])]))
                raise TimeoutError()
            make.return_value.start = start
            status = menu._upload_video_path(self.source, dict(tags=["FPS"], cover_path=str(self.source)),
                                             self.plan["start_time"], local_job=job)
        self.assertEqual(status, 1)
        self.assertEqual(make.call_count, 1)
        self.assertTrue(job.pending.exists())
        self.assertFalse(job.receipt.exists())


if __name__ == "__main__":
    unittest.main()
