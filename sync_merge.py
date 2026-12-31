"""Join replay cuts without decoding or encoding the body of the video.

MP4 edit lists can hide seconds of packets from a stream-copy HLS cut. A
single concat demuxer does not apply each edit list like a separate player.
Keep each clip's visible clock, repair only its leading partial H.264 GOP,
and align the independently decoded audio on one cumulative sample clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Event
import time

from processing_limits import run_stage
from ui_language import tr


RATE = 48_000
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
AUDIO_ARG_BUDGET = 28_000


@dataclass
class Cut:
    path: Path
    video: dict
    audio: dict | None
    # Times are integer ticks on the common video clock.
    scale: int
    first_dts: int
    start: int
    end: int
    key: int
    delay: int
    guard: int
    frames: int
    prefix: int

    @property
    def length(self):
        return self.end - self.start


@dataclass
class _Job:
    timeout: float | None
    cancel_event: Event | None
    started: float = field(default_factory=time.monotonic)

    def check(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise InterruptedError(tr("Merge cancelled.", "已停止合并。"))
        if self.timeout is not None:
            remaining = self.timeout - (time.monotonic() - self.started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired("merge", self.timeout)
            return remaining

    def run(self, args, on_tick=None):
        self.check()
        with subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
        ) as proc:
            try:
                while True:
                    wait = self.check()
                    if self.cancel_event is not None or on_tick:
                        wait = .15 if wait is None else min(wait, .15)
                    try:
                        stdout, stderr = proc.communicate(timeout=wait)
                        break
                    except subprocess.TimeoutExpired:
                        self.check()
                        if on_tick:
                            on_tick()
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
        # FFmpeg can report success after clamping backwards DTS to single
        # ticks. Such a movie is not safe to publish.
        issues = ("non-monotonic", "non-monotonous", "non monotonically", "corrupt", "error while decoding")
        if proc.returncode or any(s in stderr.lower() for s in issues):
            raise ValueError(stderr.strip()[:1000] or f"{Path(args[0]).name} ({proc.returncode})")
        return stdout


def _streams(path, ffprobe, job):
    # Only dump codec configuration here. Asking for packet hashes/data too
    # would hash or format the entire movie.
    result = job.run([ffprobe, "-v", "error", "-show_streams", "-show_data", "-of", "json", path])
    streams = json.loads(result).get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    if not video or video["index"] != 0 or len(streams) != 1 + int(bool(audio)):
        raise ValueError(tr("Expected a video track followed by at most one audio track.",
                            "需要首轨为视频，且最多有一条音轨。"))
    return video, audio


def _idr(path, packet, length_size):
    """An open-GOP recovery point can be flagged K but still need prior frames."""
    left = int(packet["size"])
    with path.open("rb") as stream:
        stream.seek(int(packet["pos"]))
        while left > length_size:
            data = stream.read(length_size + 1)
            if len(data) != length_size + 1:
                break
            size = int.from_bytes(data[:length_size], "big")
            if not 0 < size <= left - length_size:
                break
            kind = data[-1] & 31
            if kind in (1, 5):
                return kind == 5
            stream.seek(size - 1, 1)
            left -= length_size + size
    return False


def _inspect(path, ffprobe, job):
    v, a = _streams(path, ffprobe, job)
    num, scale = map(int, v["time_base"].split("/"))
    if num != 1 or scale <= 0 or not v.get("extradata"):
        raise ValueError(tr("Unsupported video clock or codec configuration.", "视频时基或编码配置不受支持。"))
    result = job.run([
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts,dts,duration,flags,pos,size", "-of", "json=compact=1", path,
    ])
    packets = json.loads(result).get("packets", [])
    visible = [p for p in packets if "D" not in p["flags"] and p["pts"] >= 0]
    if not visible or any(p.get("duration", 0) <= 0 for p in visible):
        raise ValueError(tr("No reliable visible frame durations.", "没有可用的画面时长信息。"))
    start = min(p["pts"] for p in visible)
    end = max(p["pts"] + p["duration"] for p in visible)
    first = next((i for i, p in enumerate(visible) if "K" in p["flags"]), len(visible))
    # Short cross-stream fragments may end before the next keyframe.
    body = visible[first:]
    key = body[0]["pts"] if body else end
    delay = key - body[0]["dts"] if body else packets[0]["pts"] - packets[0]["dts"]
    if (delay < 0 or any(p["pts"] >= key for p in visible[:first])
            or any(p["pts"] < key for p in body) or (body and packets[-len(body):] != body)):
        raise ValueError(tr("Open or discontinuous video cut.", "视频切点有跨组引用或不连续的时间戳。"))
    if first and (v["codec_name"] != "h264" or v.get("pix_fmt") != "yuv420p"
                  or v.get("profile") not in ("High", "Main", "Constrained Baseline", "Baseline")
                  or v.get("field_order", "progressive") not in ("progressive", "unknown")
                  or v.get("side_data_list") or key - start > 4 * scale):
        raise ValueError(tr("Cannot repair this leading group of frames safely.",
                            "首组画面过长或格式不适合局部修复。"))
    if v["codec_name"] == "h264" and body:
        if not _idr(path, body[0], int(v["nal_length_size"])):
            raise ValueError(tr("The first keyframe depends on earlier pictures.", "首个关键帧仍依赖前面的画面。"))
    # Seeking to exactly the IDR presentation timestamp can land one GOP
    # early (decode order, edit lists and rounding). Seek *inside* that GOP
    # and cancel the same offset in the preceding concat duration.
    guard = 0
    if first or len(packets) != len(visible):
        next_key = next((p["pts"] for p in body[1:] if "K" in p["flags"]), end)
        guard = min(round(0.16 * scale), (next_key - key) // 3)
    return Cut(path, v, a, scale, packets[0]["dts"], start, end, key, delay, guard, len(visible), first)


def _prefix(cut, target, ffmpeg, job):
    profile = cut.video["profile"].lower().replace("constrained ", "")
    # Give the small CPU-encoded prefix its own SPS/PPS. No B-frames here,
    # but match the copied IDR's decode delay so both PTS and DTS join cleanly.
    job.run([
        ffmpeg, "-nostdin", "-v", "warning", "-xerror", "-copyts",
        "-threads", "2", "-filter_threads", "1", "-i", cut.path,
        "-map", "0:v:0", "-frames:v", str(cut.prefix), "-vf", "setpts=PTS-STARTPTS",
        "-fps_mode", "passthrough", "-enc_time_base:v", "demux",
        "-c:v", "libx264", "-threads:v", "2", "-preset", "veryfast", "-crf", "18",
        "-profile:v", profile, "-level:v", str(cut.video["level"] / 10),
        "-bf", "0", "-x264-params", "sps-id=1", "-video_track_timescale", str(cut.scale),
        "-bsf:v", f"setts=dts=PTS-{cut.delay}", target,
    ])


def _video_input(cuts, work, ffmpeg, job, inband, progress):
    scale = cuts[0].scale
    parts = []
    cursor = 0
    def prepare(item):
        i, cut = item
        if cut.prefix:
            _prefix(cut, work / f"head_{i}.mp4", ffmpeg, job)

    def prepared(done, total):
        if progress:
            progress("cuts", done, total)
        if done == 1 or done % 5 == 0 or done == total:
            print(tr(f"[Sync] Prepared cuts {done}/{total}", f"[同步] 已处理切点 {done}/{total}"), flush=True)

    run_stage("repair", prepare, enumerate(cuts), progress=prepared, cancel=job.cancel_event)
    for i, cut in enumerate(cuts):
        if cut.prefix:
            parts.append((cursor, work / f"head_{i}.mp4", 0))
        if cut.key < cut.end:
            parts.append((cursor + cut.key - cut.start + cut.guard, cut.path, cut.key + cut.guard))
        cursor += cut.length

    lines = ["ffconcat version 1.0"]

    def micros(ticks):
        return round(ticks * 1_000_000 / scale)

    def file_line(path):
        if "\n" in str(path) or "\r" in str(path):
            raise ValueError(tr("Invalid path.", "路径包含换行符。"))
        quoted = path.as_posix().replace("'", "'\\''")
        return f"file '{quoted}'"

    if cuts[0].prefix:
        # concat takes its global SPS/PPS from the first input. Let the
        # original source supply only its headers (stop before packet zero),
        # so a repaired cross-stream clip can be joined with its peers later.
        lines.extend((file_line(cuts[0].path), f"outpoint {micros(cuts[0].first_dts) - 1}us",
                      "duration 0us"))

    for i, (at, path, seek) in enumerate(parts):
        stop = parts[i+1][0] if i + 1 < len(parts) else cursor
        lines.extend((file_line(path), f"inpoint {micros(seek)}us",
                      f"duration {micros(stop) - micros(at)}us"))
    listing = work / "video.ffconcat"
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # Only the repaired cuts need in-band H.264 parameter sets. For clean
    # keyframe-aligned cuts even the encoded video packets stay byte-exact.
    return ["-itsoffset", f"{micros(parts[0][0])}us", "-f", "concat", "-auto_convert", str(int(inband)),
            "-safe", "0", "-an", "-i", listing]


def _movie_source(cut):
    # amovie filenames pass through both the option parser and filtergraph
    # parser. The script keeps long lists out of Windows' 32767 UTF-16 limit.
    name = cut.path.as_posix()
    for special in ("\\':", "\\'[],;"):
        name = "".join(("\\" if c in special else "") + c for c in name)
    return f"amovie=filename={name}:si={cut.audio['index']}:dec_threads=1,"


def _audio_inputs(cuts, work):
    # Each file is its own input so its AAC skip_samples applies exactly once.
    # Preserve source A/V start skew and trim/pad BEFORE joining, not after.
    inputs, filters = [], []
    # Reserve room for FFmpeg, the concat list, filter script and destination.
    long_command = sum(len(str(c.path).encode("utf-16-le")) // 2 + 24 for c in cuts) > AUDIO_ARG_BUDGET
    ticks = samples = 0
    for i, cut in enumerate(cuts):
        ticks += cut.length
        stop = round(ticks * RATE / cut.scale)
        count = stop - samples
        samples = stop
        if long_command:
            source = _movie_source(cut)
        else:
            inputs.extend(("-vn", "-threads", "1", "-i", cut.path))
            source = f"[{i+1}:a:0]"
        filters.append(
            f"{source}asetpts=PTS-{cut.start}/{cut.scale}/TB,"
            f"aresample={RATE}:first_pts=0:async=1:min_hard_comp=0.001,"
            f"apad=whole_len={count},atrim=end_sample={count},asetpts=N/SR/TB[a{i}]"
        )
    filters.append("".join(f"[a{i}]" for i in range(len(cuts))) +
                   f"concat=n={len(cuts)}:v=0:a=1[audio]")
    graph = work / "audio.ffgraph"
    graph.write_text(";\n".join(filters), encoding="utf-8")
    return [*inputs, "-filter_complex_threads", "1", "-/filter_complex", graph]


def _verify(target, cuts, ffprobe, job):
    video, audio = _streams(target, ffprobe, job)
    expected = sum(c.length for c in cuts) / cuts[0].scale
    # MP4 stream duration can be one or two reorder frames shorter than the
    # last displayed B-frame. The AAC sample clock must still match exactly.
    if (int(video.get("nb_frames", 0)) != sum(c.frames for c in cuts)
            or abs(float(video.get("start_time", "inf"))) > .002
            or abs(float(video.get("duration", "inf")) - expected) > .002 + cuts[-1].delay / cuts[-1].scale
            or bool(audio) != bool(cuts[0].audio)
            or audio and (abs(float(audio.get("start_time", "inf"))) > .002
                          or abs(float(audio.get("duration", "inf")) - expected) > .002)):
        raise ValueError(tr("Merged frame count or track timing did not match. Output was not replaced.",
                            "合并后帧数或音画时间轴不符，已保留原文件。"))


def _mux(args, target, job, total, progress):
    if not progress:
        return job.run([*args, "-movflags", "+faststart", target])

    # FFmpeg writes small progress records. They are independent of the MP4
    # byte count, which is unreliable during the final faststart pass.
    position = target.with_suffix(".progress")
    last = 0

    def update():
        nonlocal last
        try:
            with position.open("rb") as stream:
                stream.seek(last)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    last += len(line)
                    if line.startswith(b"frame=") and line[6:].strip().isdigit():
                        progress("mux", min(int(line[6:]), total), total)
        except (FileNotFoundError, PermissionError):
            pass

    job.run([*args, "-stats_period", "1", "-progress", position, "-movflags", "+faststart", target],
            on_tick=update)
    update()


def merge_synced(files: list[Path], out_path: Path, *, ffmpeg: Path, ffprobe: Path,
                 timeout: float | None = None, cancel_event: Event | None = None, progress=None,
                 timing=None) -> Path:
    """Merge ordered local files. Publish only after checking the new MP4."""
    files = [Path(p).resolve(strict=True) for p in files]
    out_path = Path(out_path).absolute()
    if not files or out_path.resolve() in files or out_path.is_symlink():
        raise ValueError(tr("Check input files and output path.", "请检查输入片段与输出路径，不能覆盖原片。"))
    job = _Job(timeout, cancel_event)
    def inspect(path):
        try:
            if len(files) == 1:
                _streams(path, ffprobe, job)
                return None
            return _inspect(path, ffprobe, job)
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"{path.name} — {exc}") from exc

    def inspected(i, count):
        if progress:
            progress("probe", i, count)
        if i == 1 or i % 10 == 0 or i == count:
            print(tr(f"[Sync] Checked {i}/{count} clips", f"[同步] 已检查 {i}/{count} 段"), flush=True)

    cuts = run_stage("probe", inspect, files, progress=inspected, cancel=cancel_event)
    if len(files) == 1:
        cuts = []
    for cut in cuts[1:]:
        if (cut.video["extradata"] != cuts[0].video["extradata"]
                or cut.scale != cuts[0].scale or bool(cut.audio) != bool(cuts[0].audio)):
            raise ValueError(f"{cut.path.name} — " + tr("Incompatible codec headers, video clocks or missing audio.",
                                                       "视频编码参数、时基不一致，或有片段缺少音轨。"))

    total = sum(c.frames for c in cuts)
    heads = sum(c.prefix for c in cuts)
    if heads == total and len(files) > 1:
        raise ValueError(tr("No independently decodable video sections. Full re-encoding requires manual selection.",
                            "没有可直接复制的独立画面段，如需整片重编码请手动选择。"))
    with tempfile.TemporaryDirectory(prefix=".sync-", dir=out_path.parent) as temp:
        work = Path(temp)
        target = work / "joined.mp4"
        if len(files) == 1:
            with files[0].open("rb") as source, target.open("wb") as copy:
                while chunk := source.read(1024 * 1024):
                    job.check()
                    copy.write(chunk)
        else:
            print(tr(f"[Sync] Copy {total-heads}/{total} video frames. CPU repairs {heads} boundary frames.",
                     f"[同步] 视频直接复制 {total-heads}/{total} 帧，仅用 CPU 修复切点处 {heads} 帧。"), flush=True)
            inband = any(c.prefix or c.video.get("codec_tag_string") == "avc3" for c in cuts)
            args = [ffmpeg, "-nostdin", "-v", "warning", "-xerror", "-copyts",
                    *_video_input(cuts, work, ffmpeg, job, inband, progress)]
            if cuts[0].audio:
                args += _audio_inputs(cuts, work)
            args += ["-map", "0:v:0", "-c:v", "copy"]
            if inband:
                args += ["-tag:v", "avc3"]
            if cuts[0].audio:
                args += ["-map", "[audio]", "-c:a", "aac", "-ar", str(RATE),
                         "-b:a", "192k", "-aac_coder", "fast", "-threads:a", "1"]
            print(tr("[Sync] Joining streams and checking the timeline…", "[同步] 正在合并并校验时间轴…"), flush=True)
            _mux(args, target, job, total, progress)
            if progress:
                progress("verify", 0, 1)
            _verify(target, cuts, ffprobe, job)
        job.check()
        target.replace(out_path)
    if timing is not None:
        timing.update({c.path.name: (c.start / c.scale, c.length / c.scale) for c in cuts})
    return out_path
