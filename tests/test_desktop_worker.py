"""Desktop actions use the selected Camp users and never prompt on stdin."""
import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import all_in_one
import bili_replay_min
import desktop_accounts as accounts
import desktop_worker as worker
import local_video
import main


class DesktopWorkerTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.callback(os.chdir, Path.cwd())
        os.chdir(temp)
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.dict(os.environ, G4P_DESKTOP_PIPE=""))
        stack.enter_context(patch("builtins.input", side_effect=AssertionError("Console prompt")))
        stack.enter_context(patch("requests.Session.request", side_effect=AssertionError("Network request")))
        self.send = stack.enter_context(patch.object(worker, "send"))
        self.upload = stack.enter_context(patch.object(all_in_one, "_upload_video_path", return_value=0))
        self.template = stack.enter_context(patch.object(all_in_one, "_load_template", return_value={}))
        self.folder = Path("clips/123").resolve()
        self.folder.mkdir(parents=True)
        self.qq = Path("g4p_accounts/QQ.txt")
        self.wx = Path("g4p_accounts/微信.txt")
        self.qq.parent.mkdir()
        for i, path in enumerate((self.qq, self.wx), 1):
            path.write_text(json.dumps(dict(loginType="wx" if i == 2 else "qqconnect",
                                            userId=i, userName=path.stem, token="private")), encoding="utf8")
        self.keys = [self.qq.as_posix()]
        worker.dispatch(dict(op="select", keys=self.keys))
        self.request = dict(op="replay", count=1, accounts=self.keys, mode="human", merge=True, upload=False)
        self.rows = [dict(live_key="123", output_dir=str(self.folder), start_time=2000,
                          clip_files=["clip_2211_20.mp4"], failed_messages=[])]

    def test_stale_account_or_empty_selection_cannot_start_a_job(self):
        with patch.object(main, "run_highlight_pipeline") as run:
            with self.assertRaises(ValueError):
                worker.dispatch({**self.request, "accounts": [self.wx.as_posix()]})
            worker.dispatch(dict(op="select", keys=[]))
            with self.assertRaises(ValueError):
                worker.dispatch(self.request)
            run.assert_not_called()

    def test_selected_account_and_latest_order_are_used_without_console_login(self):
        replays = [dict(live_key=str(i), start_time=i * 10000, end_time=i * 10000 + 100) for i in (3, 2, 1)]
        client = Mock()
        client.account_manager.role_list = [dict(roleId=1, openid="mock")]
        self.stack.enter_context(patch.object(main, "_ensure_cookie", return_value=""))
        self.stack.enter_context(patch.object(main, "_fetch_bili_replays", return_value=replays))
        login = self.stack.enter_context(patch.object(main, "g4p_login", return_value=client))
        query = self.stack.enter_context(patch.object(main, "_collect_battles_in_windows", return_value=[]))
        options = dict(account_paths=worker.current_accounts(self.request), recent_count=2)
        result = main.run_highlight_pipeline(False, **options)
        self.assertEqual(["2", "3"], result["live_keys"])
        login.assert_called_once_with(account_path=self.qq, interactive=False)
        query.side_effect = RuntimeError("incomplete query")
        with self.assertRaises(main.HighlightPipelineError):
            main.run_highlight_pipeline(False, **options)
        with self.assertRaises(main.HighlightPipelineError):
            main.run_highlight_pipeline(False, ["2", "missing"], account_paths=[self.qq])

    def test_picker_marks_local_clips_and_movies(self):
        self.stack.enter_context(patch.object(worker, "CLIPS", self.folder.parent))
        folder = self.folder.parent / "123_timing_12-5_5-2_all"
        folder.mkdir()
        (folder / "clip_1700000000_12_bot.mp4").write_bytes(b"test")
        (folder / "clips_all.mp4").write_bytes(b"test")
        rows = [dict(live_key=k, start_time=k, end_time=k+5) for k in (123, 456)]
        with patch.object(main, "_ensure_cookie", return_value=""), \
                patch.object(main, "_fetch_bili_replays", return_value=rows):
            picks = worker.dispatch(dict(op="replays"))["replays"]
        self.assertEqual([(r["key"], r["has_clips"], r["has_movie"]) for r in picks],
                         [("456", False, False), ("123", True, True)])

    def test_replay_upload_uses_current_result_only_if_explicit(self):
        pipeline = self.stack.enter_context(patch.object(main, "run_highlight_pipeline",
                                                        return_value=dict(replay_results=self.rows, success_count=1)))
        movie = self.folder / "clips_all_2.mp4"
        merge = self.stack.enter_context(patch.object(worker, "merge_folder", return_value=movie))
        result = worker.dispatch(self.request)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(pipeline.call_args.kwargs["account_paths"], [self.qq])
        self.assertEqual(pipeline.call_args.kwargs["download_workers"], 4)
        self.assertEqual(merge.call_args.args[1], "sync")
        self.upload.assert_not_called()
        worker.dispatch({**self.request, "upload": True})
        self.upload.assert_called_once_with(movie, {}, 2000)
        self.upload.return_value = 1
        with self.assertRaises(ValueError):
            worker.dispatch({**self.request, "upload": True})

    def test_no_submission_after_failed_or_empty_download(self):
        with patch.object(main, "run_highlight_pipeline", return_value=dict(replay_results=self.rows, success_count=0)), \
                patch.object(worker, "merge_folder") as merge:
            for flags in (dict(failed_messages=["download failed"]), dict(skipped_reason="no matches")):
                self.rows[0].update(flags)
                with self.assertRaises(ValueError):
                    worker.dispatch({**self.request, "upload": True})
            merge.assert_not_called()
            self.upload.assert_not_called()

    def test_saved_clip_manifest_excludes_unrelated_files_and_preserves_previous_output(self):
        first = self.folder / "clip_2211_20.mp4"
        first.write_bytes(b"first")
        (self.folder / "clip_2222_15.mp4").write_bytes(b"unrelated")
        (self.folder / "replay_clips.json").write_text(json.dumps([first.name]), encoding="utf8")
        old = self.folder / "clips_all.mp4"
        old.write_bytes(b"keep this")
        self.assertEqual(worker.folder_info(self.folder)["count"], 1)
        merge = Mock(side_effect=lambda files, out, **kw: out.write_bytes(files[0].read_bytes()))
        with patch("sync_merge.merge_synced", merge):
            worker.dispatch(dict(op="merge", paths=[str(self.folder)] * 2, strategy="sync"))
        self.assertEqual(merge.call_count, 1)
        self.assertEqual(merge.call_args.args[0], [first])
        self.assertEqual(old.read_bytes(), b"keep this")
        output = self.folder / "clips_all_2.mp4"
        self.assertEqual(output.read_bytes(), b"first")
        self.send.assert_called_with("output", path=str(output))
        self.upload.assert_not_called()

    def test_local_account_cache_and_manual_clock(self):
        source = self.folder / "source.mp4"

        def folder(*paths):
            return local_video._output_folder(source, "abc", account_paths=list(paths))

        self.assertNotEqual(folder(self.wx), folder(self.qq))
        self.assertEqual(folder(self.wx, self.qq), folder(self.qq, self.wx))
        rec = SimpleNamespace(duration=120)
        info = dict(events=[dict(type="淘汰", event_ts=datetime.fromtimestamp(1700001020))])
        with self.assertRaises(ValueError):
            local_video._calibrate(rec, (1, 2), info, (130, 1))
        self.assertTrue(local_video._calibrate(rec, (1, 2), info, (6.25, 1)))
        self.assertEqual(rec.start, 1700001013.75)

    def test_local_edit_needs_no_upload_template_or_bili_auth(self):
        source = self.folder / "source.mp4"
        source.write_bytes(b"source")

        def edit(path, folder, *args, **kwargs):
            self.assertEqual(kwargs["account_paths"], [self.qq])
            folder.mkdir()
            (folder / "clips_all.mp4").write_bytes(b"edit")
            return dict(start_time=1000)

        with patch.object(local_video, "_prepare", side_effect=edit), patch.object(local_video, "LocalSubmission") as job:
            worker.dispatch(dict(op="local", accounts=self.keys, mode="human", path=str(source),
                                 upload=False, manual=False))
            self.template.assert_not_called()
            self.upload.assert_not_called()
            job.assert_not_called()
            self.assertEqual(self.send.call_args.args[0], "output")
            self.assertEqual(Path(self.send.call_args.kwargs["path"]).read_bytes(), b"edit")

    def test_manual_prompt_only_sends_display_fields(self):
        role = dict(roleName="name", openid="private")
        battle = dict(startime=2000, killingCount=3, secret="private")
        with patch("sys.stdin", io.StringIO('{"index":0,"seconds":2.75,"number":1}' + "\n")):
            self.assertEqual(worker.manual_prompt(12, [(role, battle)]), (0, 2.75, 1))
        self.assertNotIn("private", str(self.send.call_args))
        with patch("sys.stdin", io.StringIO("")):
            with self.assertRaises(InterruptedError):
                worker.manual_prompt(12, [(role, battle)])

    def test_sign_in_cancel_does_not_change_account_selection(self):
        with patch.object(accounts, "add_account", side_effect=accounts.LoginCancelled()):
            with self.assertRaises(InterruptedError):
                worker.dispatch(dict(op="login", method="wx", name="新账号"))
        self.assertEqual(accounts.selected_paths(), [self.qq])

    def test_log_redaction_and_split_writes(self):
        logger = worker.TaskLog()
        logger.write("Downloading https://example.test/private\n")
        logger.write("{'cook")
        logger.write("ies': {'key':'private'}}\n")
        logger.write("access_token=private\nauthorization: private\n")
        self.assertNotIn("private", str(self.send.call_args_list))
        self.assertIn("Downloading", str(self.send.call_args_list))
        self.assertEqual(self.send.call_count, 4)

    def test_cross_stream_cuts_use_the_same_engine(self):
        clips = [self.folder / "a.mp4", self.folder / "b.mp4"]
        output = self.folder / "cut.mp4"
        with patch("sync_merge.merge_synced") as merge:
            bili_replay_min.concat_mp4_segments(clips, output, timeout=29)
            self.assertEqual(merge.call_args.args, (clips, output))
            self.assertEqual(merge.call_args.kwargs["timeout"], 29)
        clips[0].write_bytes(b"original")
        bili_replay_min.concat_mp4_segments([clips[0]], output)
        self.assertEqual(output.read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
