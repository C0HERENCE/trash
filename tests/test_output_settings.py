"""Desktop output preferences and the last local boundary before uploading."""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

import all_in_one
import clip_catalog
import desktop_worker as worker
import local_video
import output_settings as settings


class OutputSettingsTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.root = Path(self.enter(tempfile.TemporaryDirectory()))
        self.enter(patch.object(settings, "SETTINGS", self.root / "preferences.json"))
        self.enter(patch.object(worker, "CLIPS", self.root / "clips"))
        self.enter(patch("requests.Session.request", side_effect=AssertionError("Unexpected network request")))
        self.enter(patch("builtins.print"))
        self.start = int(datetime(2026, 12, 27, 20, 26).timestamp())
        self.source = self.root / "input" / "local.mp4"
        self.source.parent.mkdir()
        self.source.write_bytes(b"untouched")
        self.template = self.root / "templates" / "game.json"
        self.template.parent.mkdir()
        self.cover = self.template.with_name("cover.jpg")
        self.cover.write_bytes(b"test")
        self.template.write_text(json.dumps(dict(tags=["game"], cover_path="cover.jpg", description="开场")), encoding="utf8")

    def test_independent_common_and_default_locations(self):
        def local_path(prefs):
            return local_video._output_folder(self.source, "abc", output_root=prefs["local_root"])
        self.assertEqual(local_path(settings.read_preferences()).parent, self.source.parent)
        replay = self.root / "直播 切片"
        other = self.root / "本地"
        prefs = worker.dispatch(dict(op="preferences", preferences=dict(replay_root=str(replay), local_root=str(other))))
        self.assertEqual(prefs, settings.read_preferences())
        self.assertEqual(local_path(prefs), other / "local")
        self.assertTrue(replay.is_dir())
        for folder in (replay / "live", other / "local", other / "unrelated"):
            folder.mkdir()
            (folder / "clip_1700000000_17.mp4").write_bytes(b"clip")
        (other / "local/local_plan.json").write_text("{}", encoding="utf8")
        self.assertEqual({x["name"] for x in worker.folders()}, {"live", "local"})
        common = settings.save_preferences(dict(replay_root=str(replay), local_root=str(replay)))
        self.assertEqual(len(worker.folders()), 1)
        self.assertEqual(local_path(common), replay / "local")
        self.assertEqual(local_path(settings.save_preferences({})).parent, self.source.parent)
        self.assertTrue((replay / "live/clip_1700000000_17.mp4").exists())
        self.assertEqual(self.source.read_bytes(), b"untouched")

    def test_invalid_preferences_do_not_overwrite_saved_configuration(self):
        original = settings.save_preferences(dict(title="旧标题"))
        for bad in (dict(ReplayRoot=str(self.root), Title="wrong fields"),
                    dict(local_root="relative"), dict(replay_root=str(self.source)),
                    dict(template_path=str(self.source)), dict(title="x" * 76 + "{date}")):
            with self.assertRaises(ValueError):
                settings.save_preferences(bad)
            self.assertEqual(settings.read_preferences(), original)

    def test_template_and_title_default_and_expansion(self):
        self.assertEqual(settings.upload_title("", self.start), "回放 2026年12月27日")
        settings.save_preferences(dict(title="高光 {date} {time}", template_path=str(self.template)))
        template = settings.upload_template()
        self.assertEqual(template["cover_path"], str(self.cover))
        self.assertEqual(settings.upload_title(template["title"], self.start), "高光 2026-12-27 20:26")
        self.assertNotIn("title", json.loads(self.template.read_text(encoding="utf8")))

    def test_review_uses_original_replay_date_offline_even_without_highlights(self):
        settings.save_preferences(dict(title="高光 {date} {time}", template_path=str(self.template)))
        folder = self.root / "123456789012345678"
        folder.mkdir()
        movie = folder / "clips_all.mp4"
        movie.write_bytes(b"video")
        clip_catalog._save(folder / clip_catalog.INDEX, dict(recording_start=self.start, clips={}))
        clip_catalog.catalog(folder, movie=movie, files=[])
        with patch.object(all_in_one, "_get_replay_start_time_by_live_key", side_effect=AssertionError("network")):
            preview = worker.dispatch(dict(op="upload_preview", path=str(movie)))
        self.assertEqual(preview, dict(start=self.start, title="高光 2026-12-27 20:26", description="开场"))

    def test_review_does_not_submit_and_uses_matching_movie_description(self):
        settings.save_preferences(dict(title="高光 {date}", template_path=str(self.template)))
        movie = self.root / "clips_all_2.mp4"
        movie.write_bytes(b"video")
        note = "超级精彩击杀\n00:12  爆头淘汰、团灭标记"
        clip_catalog._save(movie.with_suffix(".timeline.json"),
                           dict(signature=clip_catalog._signature(movie), description=note))
        with patch.object(all_in_one, "_upload_video_path", return_value=0) as submit:
            preview = worker.dispatch(dict(op="upload_preview", path=str(movie), start=self.start))
            submit.assert_not_called()
            self.assertEqual(preview["title"], "高光 2026-12-27")
            self.assertEqual(preview["description"], "开场\n\n" + note)
            worker.dispatch(dict(op="upload", path=str(movie), start=self.start, preview=preview))
            submit.assert_called_once_with(movie, settings.upload_template(), self.start)
            movie.write_bytes(b"new edit changed the timeline")
            with self.assertRaises(ValueError):
                worker.dispatch(dict(op="upload", path=str(movie), start=self.start, preview=preview))
            self.assertEqual(submit.call_count, 1)

    def test_sdk_page_meta_and_receipt_lookup_use_the_same_title(self):
        template = dict(tags=["game"], cover_path=str(self.cover), title="战报 {date}", description="简介")
        with patch.object(local_video, "_credential", return_value=Mock()):
            job = local_video.LocalSubmission(self.root, dict(start_time=self.start), title=template["title"])
        class EndPreview(Exception):
            pass
        sdk = all_in_one.video_uploader
        original = sdk.VideoMeta
        with patch.object(sdk, "VideoUploaderPage", wraps=sdk.VideoUploaderPage) as page, \
                patch.object(sdk, "VideoMeta", side_effect=EndPreview) as meta, self.assertRaises(EndPreview):
            all_in_one._upload_video_path(self.source, template, self.start, local_job=job)
        self.assertEqual(job.title, page.call_args.args[1])
        self.assertEqual(job.title, meta.call_args.kwargs["title"])
        with patch.object(sdk.Picture, "from_file", return_value=sdk.Picture()):
            self.assertEqual(original(**meta.call_args.kwargs).desc, "简介")
        self.assertEqual(self.source.name, "local.mp4")
        self.assertEqual(self.source.read_bytes(), b"untouched")

    def test_unconfirmed_submission_checks_original_title_after_setting_change(self):
        plan = dict(start_time=self.start)
        (self.root / "submit_pending.json").write_text(json.dumps(dict(cid=123, title="旧标题")), encoding="utf8")
        with patch.object(local_video, "_credential", return_value=Mock()), \
                patch.object(local_video, "_archives", return_value=[]) as lookup:
            job = local_video.LocalSubmission(self.root, plan, title="新标题")
            with self.assertRaises(ValueError):
                job.ready()
            lookup.assert_called_once_with(job.credential, "旧标题")
