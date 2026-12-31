"""选项 10 的模式切换、校时与片段标注，全部离线验证。"""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import all_in_one as menu
import local_media as media
import local_video as local
import ui_language


class LocalModeTests(unittest.TestCase):
    def setUp(self):
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.rec = media.Recording(Path("录像.mp4"), 100, {}, False, list(range(100)), {},
                                   1700000000, "直播内嵌时间")

    def matches(self, *events):
        return [dict(start_time=self.rec.start, start_time_text="11-14 10:00", events=[
            dict(type=kind, offset=t, event_ts=datetime.fromtimestamp(self.rec.start + t),
                 target_is_ai=bot, target=None if bot else "对手甲")
            for t, kind, bot in events])]

    def timeline(self, clips, matches, mode):
        with patch.object(Path, "write_text", autospec=True) as write:
            local._write_timeline(Path("输出"), self.rec, clips, matches, mode=mode)
        path, text = write.call_args.args[:2]
        self.assertEqual(path.name, "highlight_timeline.txt")
        for seg in clips:
            self.assertIn(seg["file"], text)
        return text

    def test_independent_timing_and_output_identity(self):
        from clip_labels import ClipTiming
        timing = ClipTiming((15, 6), (3, 1))
        matches = self.matches((20, "击倒", False), (25, "淘汰", True), (65, "淘汰", True))
        with patch.object(media, "_align_counter"):
            clips = media.align_events(self.rec, matches, timing=timing)
        self.assertEqual([(s["start"], s["end"]) for s in clips], [(5, 26), (62, 66)])
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "a.mp4"
            self.assertNotEqual(local._output_folder(source, "a", timing=timing),
                                local._output_folder(source, "a"))
            self.assertEqual(local._output_folder(source, "a", timing=ClipTiming((12, 5), (12, 5))),
                             local._output_folder(source, "a"))

    def test_menu_mode_matching_and_cancel(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(menu, "CLIP_MODE_PATH", Path(temp) / "mode.json"), \
                patch.object(menu, "do_login"), patch.object(menu, "do_download"), patch.object(menu, "do_cleanup"), \
                patch.object(menu, "_schedule_shutdown") as shutdown, \
                patch.object(menu, "_upload_video_path") as upload:
            for mode in ("human", "all", "super"):
                local._write(menu.CLIP_MODE_PATH, {"mode": mode})
                for matching in ([""], ["1"], ["2"], ["9", "2"], ["0"]):
                    choices = ["10", *matching, "0"]
                    with self.subTest(mode=mode, matching=matching), \
                            patch.object(local, "choose_video", return_value="录像.mp4") as choose, \
                            patch("builtins.input", side_effect=choices) as prompt, \
                            patch.object(menu, "_load_template", return_value={}) as template, \
                            patch.object(local, "run", return_value=0) as run:
                        self.assertEqual(menu.main(), 0)
                        self.assertEqual(prompt.call_count, len(choices))
                        choose.assert_called_once_with()
                        if matching[-1] == "0":
                            template.assert_not_called()
                            run.assert_not_called()
                        else:
                            kwargs = {"manual": True} if matching[-1] == "2" else {}
                            run.assert_called_once_with("录像.mp4", {}, upload, mode=mode, **kwargs)
            shutdown.assert_not_called()
            upload.assert_not_called()

    def test_main_menu_and_local_options_use_english(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(ui_language, "LANGUAGE_PATH", Path(temp) / "language.txt"), \
                patch.object(menu, "CLIP_MODE_PATH", Path(temp) / "mode.json"), \
                patch.object(local, "choose_video", return_value="test.mp4"), \
                patch.object(local, "run") as run, patch("builtins.print") as output, \
                patch("builtins.input", side_effect=["11", "0", "10", "0", "0"]) as prompts:
            self.assertEqual(menu.main(), 0)
        run.assert_not_called()
        text = "\n".join(c.args[0] for c in output.call_args_list + prompts.call_args_list)
        self.assertNotRegex(text, r"[\u4e00-\u9fff]")
        for option in ("[11] Clip mode and epic shots settings", "[3] epic shots",
                       "[4] Edit epic shots filters", "[1] Automatic matching", "[2] Manual calibration"):
            self.assertIn(option, text)

    def test_human_window_ignores_overlapping_and_standalone_bots(self):
        # 第 26 秒的人机出现在活人片段内，仍不应将终点从 27 秒延长至 31 秒。
        matches = self.matches((20, "击倒", False), (22, "淘汰", False),
                               (26, "淘汰", True), (60, "击倒", True))
        with patch.object(media, "_counter_changes", return_value=[(22, 90), (26, 95)]):
            clips = media.align_events(self.rec, matches, mode="human")
        self.assertEqual([(s["start"], s["end"]) for s in clips], [(8, 27)])
        self.assertEqual(clips[0]["file"], "clip_1700000008_19_human.mp4")
        self.assertEqual([e["offset"] for e in clips[0]["events"]], [20, 22])
        text = self.timeline(clips, matches, "human")
        self.assertIn("Human (knockdowns 1, eliminations 1)", text)
        self.assertIn("Bot (knockdowns 0, eliminations 0)", text)
        self.assertNotIn("00:26.000", text)
        self.assertNotIn("01:00.000", text)

    def test_bots_still_calibrate_human_knockdown(self):
        self.rec.clock = "文件时间估算"
        matches = self.matches((20, "淘汰", True), (45, "淘汰", True),
                               (60, "击倒", False), (80, "淘汰", True))
        with patch.object(media, "_counter_changes", side_effect=[[(21, 80)], [(46, 80)], [(81, 80)]]):
            clips = media.align_events(self.rec, matches, mode="human")
        self.assertEqual(self.rec.start, 1699999999)
        self.assertEqual([(s["start"], s["end"]) for s in clips], [(49, 66)])

    def test_only_bots_no_human_clip(self):
        matches = self.matches((20, "击倒", True), (22, "淘汰", True))
        with patch.object(media, "_counter_changes", return_value=[(22, 80)]), self.assertRaises(ValueError):
            media.align_events(self.rec, matches, mode="human")

    def test_keyframe_merge_recomputes_mixed_label(self):
        # 两段原本相隔 1 秒，对齐关键帧后重叠。
        self.rec.keys = list(range(0, 100, 4))
        matches = self.matches((20, "击倒", True), (38, "击倒", False))
        clips = media.align_events(self.rec, matches, mode="all")
        self.assertEqual([s["file"] for s in clips], ["clip_1700000008_36_mixed.mp4"])

    @unittest.skipUnless(media.FFMPEG.is_file() and media.PROBE.is_file(), "需要本地 FFmpeg")
    def test_ffmpeg_merges_chinese_clip_names(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "中文目录"
            folder.mkdir()
            clips = [dict(file=f"clip_{n}_1_{label}.mp4", duration=1)
                     for n, label in enumerate(("活人", "人机", "混合"))]
            for seg in clips:
                media._ffmpeg("-f", "lavfi", "-i", "color=s=96x64:r=5:d=1",
                              "-c:v", "libx264", "-bf", "0", folder / seg["file"])
            merged = folder / "clips_all.mp4"
            media._merge(self.rec, clips, folder, merged)
            fmt, _, _ = media._probe(merged)
            self.assertAlmostEqual(float(fmt["duration"]), 3, places=2)

    def test_all_mode_labels_each_segment_and_event(self):
        matches = self.matches((20, "击倒", False), (26, "淘汰", True),
                               (60, "击倒", True), (90, "淘汰", False))
        with patch.object(media, "_counter_changes", side_effect=[[(26, 80)], [(90, 80)]]):
            clips = media.align_events(self.rec, matches, mode="all")
        self.assertEqual([s["file"] for s in clips], [
            "clip_1700000008_23_mixed.mp4", "clip_1700000048_17_bot.mp4", "clip_1700000078_17_human.mp4"])
        text = self.timeline(clips, matches, "all")
        for stamp, kind, who in (("00:20.000", "Knockdown", "Human"), ("00:26.000", "Elimination", "Bot"),
                                 ("01:00.000", "Knockdown", "Bot"), ("01:30.000", "Elimination", "Human")):
            self.assertTrue(any(stamp in line and kind in line and who in line
                                for line in text.splitlines()), (stamp, kind, who))
