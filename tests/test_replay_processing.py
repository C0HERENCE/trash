"""离线验证回放片段复用、下载重试和投稿换线。"""
import asyncio
import subprocess
import tempfile
import unittest
from itertools import count
from pathlib import Path
from unittest.mock import Mock, patch

import all_in_one as menu
import bili_replay_min as replay
import main


class ReplayProcessingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clip = Path(folder.name) / "clip.mp4"

    def test_reuse_only_complete_clips(self):
        with patch.object(main.subprocess, "run") as probe:
            self.assertFalse(main._clip_is_complete(self.clip, 20))
            self.clip.touch()
            self.assertFalse(main._clip_is_complete(self.clip, 20))
            probe.assert_not_called()

            self.clip.write_bytes(b"video")
            probe.return_value = subprocess.CompletedProcess([], 0, stdout="19.75\n")
            self.assertTrue(main._clip_is_complete(self.clip, 20))
            self.assertFalse(main._clip_is_complete(self.clip, 30))
            probe.return_value = subprocess.CompletedProcess([], 1, stdout="20.00\n")
            self.assertFalse(main._clip_is_complete(self.clip, 20))
            probe.side_effect = subprocess.TimeoutExpired("ffprobe", 30)
            self.assertFalse(main._clip_is_complete(self.clip, 20))

    def test_stalled_download_is_killed_and_retried(self):
        self.clip.write_bytes(b"partial")
        stalled, complete = Mock(returncode=-1), Mock(returncode=0)
        stalled.communicate.side_effect = [
            subprocess.TimeoutExpired("ffmpeg", 5),
            subprocess.TimeoutExpired("ffmpeg", 5),
            (None, ""),
        ]
        complete.communicate.return_value = (None, "")
        with patch.object(replay, "time") as clock, \
                patch.object(replay.subprocess, "Popen", side_effect=[stalled, complete]) as launch:
            clock.monotonic.side_effect = count(0, 5)
            replay.cut_hls_segment("demo.m3u8", 0, 20, str(self.clip), stall_seconds=4)
        stalled.kill.assert_called_once_with()
        self.assertEqual(launch.call_count, 2)
        complete.kill.assert_not_called()

    def test_live_upload_switches_lines_only_before_submit(self):
        self.clip.write_bytes(b"video")
        template = dict(tags=["FPS"], cover_path=str(self.clip))
        with patch.object(menu, "_ensure_bili_credential", return_value=object()), \
                patch.object(menu, "sync", asyncio.run), \
                patch.object(menu.video_uploader, "VideoMeta"), \
                patch.object(menu.video_uploader, "VideoUploader") as make:
            async def start():
                if make.call_count == 1:
                    raise ConnectionError("transfer failed")
                callback = make.return_value.add_event_listener.call_args.args[1]
                callback(dict(name="PRE_SUBMIT", data=[dict(videos=[dict(cid=123)])]))
                raise TimeoutError("submission result unknown")

            make.return_value.start = start
            self.assertEqual(menu._upload_video_path(self.clip, template), 1)
            self.assertEqual(make.call_count, 2)
            first, second = make.call_args_list
            self.assertNotEqual(first.kwargs["line"], second.kwargs["line"])
