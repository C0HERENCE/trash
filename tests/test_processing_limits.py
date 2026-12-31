"""Offline checks for shared processing budgets, ordering and upload limits."""
import asyncio
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import time

import all_in_one
import desktop_worker
import main
from processing_limits import limit, processing_limits, run_stage


class ParallelTests(TestCase):
    def test_nested_folders_share_probe_budget(self):
        lock = Lock()
        start = Barrier(2, timeout=4)
        active = peak = 0

        def inspect(i):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(.015)
            with lock:
                active -= 1
            return i

        def folder(n):
            start.wait()
            return run_stage("probe", inspect, range(n, n + 5))

        with processing_limits(dict(merge_workers="2", probe_workers="2")):
            result = run_stage("merge", folder, [0, 5])
        self.assertEqual(result, [list(range(5)), list(range(5, 10))])
        self.assertEqual(peak, 2)
        self.assertEqual(limit("probe"), 1)

    def test_results_keep_submission_order_and_cancel_before_next_job(self):
        finished = Event()

        def task(i):
            if i == 0:
                self.assertTrue(finished.wait(3))
            else:
                finished.set()
            return i
        with processing_limits(dict(local_workers="2")):
            self.assertEqual(run_stage("local", task, [0, 1]), [0, 1])
            with self.assertRaises(InterruptedError):
                run_stage("local", self.fail, [1, 2], cancel=finished)

    def test_role_sessions_are_isolated(self):
        original = SimpleNamespace(account_manager=SimpleNamespace(game_open_id="original"))
        start = Barrier(2, timeout=3)

        def fetch(name):
            with main.role_client(original, {"openid": name}) as client:
                start.wait()
                return client.account_manager.game_open_id

        with processing_limits(dict(battle_workers="2")):
            self.assertEqual(run_stage("battle", fetch, ["a", "b"]), ["a", "b"])
        self.assertEqual(original.account_manager.game_open_id, "original")

    def test_concurrent_merges_return_movies_in_order(self):
        start = Barrier(2, timeout=3)
        paths = [Path("first").resolve(), Path("second").resolve()]

        def merge(path, strategy, cancel, lanes):
            self.assertEqual(lanes, 2)
            start.wait()
            return path / "clips_all.mp4"

        with (processing_limits(dict(merge_workers="2")),
              patch.object(desktop_worker, "merge_folder", merge),
              patch.object(desktop_worker, "send")):
            result = desktop_worker.merge_batch(paths, "sync", Event())
        self.assertEqual(result, [path / "clips_all.mp4" for path in paths])

    def test_upload_chunks_never_exceed_server_limit(self):
        class Uploader:
            async def _preupload(self, count):
                return dict(threads=count, chunk_size=42)
        with patch.object(all_in_one.video_uploader, "VideoUploader", Uploader):
            with processing_limits(dict(upload_workers="0")):
                self.assertIs(all_in_one._uploader_type(), Uploader)
            with processing_limits(dict(upload_workers="3")):
                uploader = all_in_one._uploader_type()()
                for server in (1, 8):
                    self.assertEqual(asyncio.run(uploader._preupload(server)),
                                     dict(threads=min(server, 3), chunk_size=42))
