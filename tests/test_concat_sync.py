"""Offline FFmpeg regression tests for the replay merge path."""

from array import array
import contextlib
import io
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

import concat_clips
import sync_merge
from processing_limits import processing_limits


ROOT = Path(__file__).resolve().parents[1]
FFMPEG = ROOT / "bin" / "ffmpeg.exe"
FFPROBE = ROOT / "bin" / "ffprobe.exe"


def run_media(*args):
    return subprocess.check_output(
        args, stdin=subprocess.DEVNULL, creationflags=sync_merge.NO_WINDOW, timeout=45,
    )


def packets(path):
    data = run_media(FFPROBE, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "stream=time_base:packet=pts,dts,duration,flags,data_hash",
                     "-show_data_hash", "sha256", "-of", "json", path)
    info = json.loads(data)
    return int(info["streams"][0]["time_base"].split("/")[1]), info["packets"]


def pcm(path, source=False):
    # Independent source playback honours its timestamps. Continuous movie
    # playback deliberately ignores gaps in the muxed audio timestamps.
    graph = ("aresample=12000:async=1:first_pts=0:min_hard_comp=0.001" if source
             else "asetpts=N/SR/TB,aresample=12000")
    return array("h", run_media(FFMPEG, "-v", "error", "-xerror", "-copyts",
                                "-i", path, "-map", "0:a:0", "-af", graph,
                                "-ac", "1", "-f", "s16le", "pipe:1"))


@unittest.skipUnless(FFMPEG.is_file() and FFPROBE.is_file(), "requires bundled FFmpeg")
class SyncMergeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=ROOT, prefix="录屏 'cuts' ")
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        cls.source = cls.folder / "source.mp4"
        # A repeatable, non-periodic waveform exposes even a single AAC frame
        # inserted or lost. B-frames force display/decode order to differ.
        run_media(FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                  "testsrc2=size=192x108:rate=30:duration=19", "-f", "lavfi", "-i",
                  "anoisesrc=seed=42:amplitude=0.2:r=48000:d=19",
                  "-af", "lowpass=f=2600:p=2,lowpass=f=2500:p=2",
                  "-c:v", "libx264", "-threads:v", "2", "-preset", "veryfast",
                  "-crf", "17", "-bf", "2", "-g", "60", "-sc_threshold", "0",
                  "-c:a", "aac", "-b:a", "128k", cls.source)
        cls.files = []
        for i, start in enumerate((0.71, 4.33, 8.45, 13.5)):
            path = cls.folder / f"clip_{i}_3_活人.mp4"
            run_media(FFMPEG, "-v", "error", "-ss", str(start), "-i", cls.source,
                      "-t", "3.037", "-c", "copy", path)
            cls.files.append(path)

    def merge(self, files, name):
        with contextlib.redirect_stdout(io.StringIO()):
            return sync_merge.merge_synced(files, self.folder / name,
                                           ffmpeg=FFMPEG, ffprobe=FFPROBE, timeout=45)

    def test_hidden_preroll_and_continuous_waveform(self):
        before = [p.read_bytes() for p in self.files]
        target = self.merge(self.files, "movie.mp4")
        self.assertEqual(before, [p.read_bytes() for p in self.files])
        self.assert_timeline(target, self.files)

    def test_desktop_progress_reports_real_preparation_and_mux_counts(self):
        events = []
        with contextlib.redirect_stdout(io.StringIO()), processing_limits({"probe_workers": "3", "repair_workers": "2"}):
            result = sync_merge.merge_synced(
                self.files, self.folder / "desktop.mp4", ffmpeg=FFMPEG, ffprobe=FFPROBE,
                timeout=45, progress=lambda *event: events.append(event))
        self.assertEqual(events[-1], ("verify", 0, 1))
        for stage in ("probe", "cuts"):
            self.assertEqual([e[1] for e in events if e[0] == stage], [1, 2, 3, 4])
        mux = [e[1] for e in events if e[0] == "mux"]
        self.assertEqual(mux, sorted(mux))
        self.assertEqual(mux[-1], len(packets(result)[1]))
        self.assertFalse(list(self.folder.glob(".sync-*")))

    def test_cross_stream_clip_can_be_joined_again(self):
        # A highlight can itself span two HLS sources. Its repaired prefix
        # must not become its global codec configuration on the second join.
        cross = self.merge(self.files[1:3], "cross.mp4")
        first = self.merge([cross, self.files[3]], "cross_first.mp4")
        middle = self.merge([self.files[0], cross, self.files[3]], "cross_middle.mp4")
        self.assert_timeline(first, self.files[1:])
        self.assert_timeline(middle, self.files)
        changed = self.folder / "other-sps.mp4"
        run_media(FFMPEG, "-v", "error", "-i", self.source, "-c", "copy",
                  "-bsf:v", "h264_metadata=level=4.2", changed)
        with self.assertRaises(ValueError):
            self.merge([cross, changed], "rejected.mp4")

    def assert_timeline(self, target, files):
        scale, merged = packets(target)
        self.assertTrue(all("D" not in p["flags"] for p in merged))
        self.assertTrue(all(b["dts"] - a["dts"] > scale / 1000
                            for a, b in zip(merged, merged[1:])))
        audio = pcm(target)
        offset = index = copied = 0
        for file in files:
            base, data = packets(file)
            self.assertEqual(scale, base)
            self.assertTrue(any("D" in p["flags"] for p in data))
            shown = [p for p in data if "D" not in p["flags"] and p["pts"] >= 0]
            first = min(p["pts"] for p in shown)
            end = max(p["pts"] + p["duration"] for p in shown)
            key = next(i for i, p in enumerate(shown) if "K" in p["flags"])
            self.assertGreater(key, 0)
            # No GOP before the join is visible. After its leading partial
            # GOP, every non-IDR packet must match the input byte for byte.
            for i, original in enumerate(shown[key:], key):
                actual = merged[index + i]
                self.assertAlmostEqual(actual["pts"], offset + original["pts"] - first, delta=1)
                if "K" not in original["flags"]:
                    self.assertEqual(actual["data_hash"], original["data_hash"])
                    copied += 1
            source = pcm(file, source=True)
            for at in (0.15, 1.5, 2.7):
                start = round(12000 * (first / scale + at))
                pos = round(12000 * (offset / scale + at))
                a, b = source[start:start+2400], audio[pos:pos+2400]
                score = sum(x*y for x, y in zip(a, b)) / math.sqrt(sum(x*x for x in a) * sum(y*y for y in b))
                self.assertGreater(score, .90, (file.name, at, score))
            offset += end - first
            index += len(shown)
        self.assertGreater(copied, len(merged) / 2)
        self.assertEqual(index, len(merged))
        self.assertAlmostEqual(len(audio) / 12000, offset / scale, delta=.022)
        run_media(FFMPEG, "-v", "error", "-xerror", "-threads", "2", "-i", target,
                  "-fps_mode", "passthrough", "-f", "null", "-")

    def test_aligned_inputs_copy_every_video_packet(self):
        with patch.object(sync_merge, "_prefix", side_effect=AssertionError("unexpected encode")):
            target = self.merge([self.source, self.source], "aligned.mp4")
        original, merged = (packets(p)[1] for p in (self.source, target))
        self.assertEqual([p["data_hash"] for p in merged], 2 * [p["data_hash"] for p in original])

    def test_late_audio_then_preroll_with_long_command_script(self):
        # Older replays have non-zero video starts and delayed audio. Later
        # downloads in the very same folder can have hidden pre-roll instead.
        skewed = self.folder / "延迟[1], 音轨;1.mp4"
        run_media(FFMPEG, "-v", "error", "-copyts", "-itsoffset", "1.869", "-i", self.source,
                  "-itsoffset", "2.090", "-i", self.source, "-map", "0:v:0", "-map", "1:a:0",
                  "-t", "5", "-c", "copy", skewed)
        with patch.object(sync_merge, "AUDIO_ARG_BUDGET", 1):
            joined = self.merge([skewed, self.files[0]], "mixed.mp4")
        scale, video = packets(skewed)
        start = min(p["pts"] for p in video) / scale
        self.assertAlmostEqual(start, 1.869, delta=.001)
        original, audio = pcm(skewed, source=True), pcm(joined)
        self.assertLess(max(map(abs, audio[:1200])), 10)  # Keep ~0.2s of source silence.
        pos = round(12000 * start)
        a, b = original[pos+6000:pos+8400], audio[6000:8400]
        score = sum(x*y for x, y in zip(a, b)) / math.sqrt(sum(x*x for x in a) * sum(y*y for y in b))
        self.assertGreater(score, .90)
        retimed = self.folder / "other-clock.mp4"
        run_media(FFMPEG, "-v", "error", "-i", skewed, "-video_track_timescale", "90000",
                  "-c", "copy", retimed)
        with self.assertRaises(ValueError):
            self.merge([skewed, retimed], "incompatible.mp4")
        self.assertFalse((self.folder / "incompatible.mp4").exists())

    def test_single_clip_and_cancellation_during_mux(self):
        source = self.files[0]
        target = self.merge([source], "single.mp4")
        original = source.read_bytes()
        self.assertEqual(original, target.read_bytes())
        cancelled, started = Event(), []
        popen = subprocess.Popen

        def cancel_at_mux(args, **kwargs):
            proc = popen(args, **kwargs)
            if "-movflags" in args:
                started.append(proc)
                cancelled.set()
            return proc

        with patch.object(subprocess, "Popen", new=cancel_at_mux), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(InterruptedError):
                sync_merge.merge_synced([self.source, self.source], target, ffmpeg=FFMPEG,
                                         ffprobe=FFPROBE, cancel_event=cancelled)
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll())
        with self.assertRaises(subprocess.TimeoutExpired):
            sync_merge.merge_synced([source], target, ffmpeg=FFMPEG, ffprobe=FFPROBE, timeout=0)
        self.assertEqual(original, target.read_bytes())
        self.assertFalse(list(self.folder.glob(".sync-*")))

    def test_missing_track_and_failed_verification_preserve_output(self):
        silent = self.folder / "silent.mp4"
        run_media(FFMPEG, "-v", "error", "-i", self.source, "-map", "0:v:0", "-c", "copy", silent)
        target = self.merge([silent, silent], "silent_join.mp4")
        before = target.read_bytes()
        with self.assertRaises(ValueError):
            self.merge([self.source, silent], target.name)
        with patch.object(sync_merge, "_verify", side_effect=ValueError("fail after mux")):
            with self.assertRaisesRegex(ValueError, "fail after mux"):
                self.merge([silent, silent], target.name)
        self.assertEqual(before, target.read_bytes())
        self.assertFalse(list(self.folder.glob(".sync-*")))
        with self.assertRaises(ValueError):
            self.merge(self.files, self.files[0].name)

    def test_explicit_render_preserves_previous_norm_folder(self):
        old = self.folder / "_norm" / self.files[0].name
        old.parent.mkdir()
        old.write_bytes(b"previous render")
        argv = ["concat_clips.py", "--dir", str(self.folder), "--out", "render.mp4",
                "--strategy", "reencode", "--cpu-only", "--workers", "2"]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            concat_clips.main()
        self.assertEqual(old.read_bytes(), b"previous render")
        self.assertEqual(list(old.parent.iterdir()), [old])
        self.assertFalse(list(self.folder.glob(".merge-*")))
        run_media(FFMPEG, "-v", "error", "-xerror", "-threads", "2", "-i", self.folder / "render.mp4",
                  "-fps_mode", "passthrough", "-f", "null", "-")

    def test_cli_defaults_to_sync_and_never_probes_gpu(self):
        def copy_first(files, target, **kwargs):
            self.assertEqual(files, self.files)
            target.write_bytes(files[0].read_bytes())

        for strategy in ([], ["--strategy", "sync"], ["--strategy", "audiofix"]):
            argv = ["concat_clips.py", "--dir", str(self.folder), "--out", "dispatch.mp4", *strategy]
            with patch.object(sys, "argv", argv), patch.object(concat_clips, "merge_synced", side_effect=copy_first) as merge, \
                    patch.object(concat_clips, "detect_gpu_encoder", side_effect=AssertionError("GPU probe")), \
                    contextlib.redirect_stdout(io.StringIO()):
                concat_clips.main()
                merge.assert_called_once()


if __name__ == "__main__":
    unittest.main()
