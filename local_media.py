"""本地录制的时间定位与剪辑。所有媒体工具均使用项目自带的 FFmpeg。"""
from __future__ import annotations

import bisect
import json
import re
import statistics
import subprocess
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from auto_cut import preprocess_wonderful

BIN = Path(__file__).resolve().parent / "bin"
PROBE = BIN / "ffprobe.exe"
FFMPEG = BIN / "ffmpeg.exe"
BEFORE, AFTER = 12, 5


@dataclass
class Recording:
    path: Path
    duration: float
    video: dict
    audio: bool
    keys: list[float]
    decode_times: dict[float, float]
    start: int
    clock: str
    origin: float = 0.0


def _probe(path):
    data = json.loads(subprocess.check_output([
        PROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", path
    ]))
    video = next((s for s in data["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    if not video or float(data["format"].get("duration", 0)) <= 0:
        raise ValueError(f"无法读取视频或时长，请确认录制已结束：{path.name}")
    return data["format"], video, audio


def _read_keys(path, stream, origin):
    # 只读关键帧开头的直播 SEI。录屏工具会保留采集时间 pts 和推流时间 ts。
    keys, decode_times, stamps = [], {}, []
    cmd = [PROBE, "-v", "error", "-select_streams", str(stream),
           "-show_entries", "packet=pts_time,dts_time,pos,size,flags", "-of", "compact=p=0", path]
    with path.open("rb") as src, subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        for line in proc.stdout:
            if b"flags=K" not in line:
                continue
            fields = dict(part.split("=", 1) for part in line.decode("ascii").strip().split("|") if "=" in part)
            if fields.get("pts_time", "N/A") == "N/A":
                continue
            t = round(float(fields["pts_time"]) - origin, 6)
            if t < 0 or keys and t <= keys[-1]:
                continue
            keys.append(t)
            if fields.get("dts_time", "N/A") != "N/A":
                decode_times[t] = round(float(fields["dts_time"]) - origin, 6)
            if not fields.get("pos", "").isdigit():
                continue
            src.seek(int(fields["pos"]))
            head = src.read(min(int(fields["size"]), 8192))
            heartbeat = re.search(rb'"heart_beat"\s*:\s*\{[^}]*"ts"\s*:\s*(\d{13})', head)
            if heartbeat:
                capture = re.search(rb'"pts"\s*:\s*(\d{13})', head)
                ts = int(heartbeat[1])
                if capture and abs(int(capture[1]) - ts) < 10000:
                    ts = int(capture[1])
                stamps.append(ts / 1000 - t)
    if proc.returncode or not keys:
        raise ValueError("未找到可用的关键帧，请检查原视频。")
    return keys, decode_times, stamps


def _clock(path, fmt, video, duration, stamps):
    if len(stamps) >= 2:
        if max(stamps) - min(stamps) > 3:
            raise ValueError("直播时间出现跳变，可能是断流或已经剪辑的文件。请选连续录制的原片。")
        return round(statistics.median(stamps)), "直播内嵌时间"
    sidecar = path.with_suffix(".timing.json")
    if sidecar.is_file():
        data = json.loads(sidecar.read_text(encoding="utf-8-sig"))
        if (data.get("file", path.name) != path.name or
                abs(data.get("duration_ms", 0) / 1000 - duration) > 2):
            raise ValueError("同名 timing.json 与视频不匹配，请确认录制文件。")
        anchors = [(a["sei"] - a["ms"]) / 1000 for a in data.get("anchors", []) if a.get("sei")]
        if anchors:
            if max(anchors) - min(anchors) > 3:
                raise ValueError("录制索引存在时间跳变，无法自动对齐。")
            return round(statistics.median(anchors)), "录制时间索引"
        if data.get("origin_ms"):
            return round(data["origin_ms"] / 1000), "录制时间索引"
    for name in (path.stem, path.parent.name):
        match = re.search(r"(?<!\d)(20\d\d)[-_.]?(\d\d)[-_.]?(\d\d)[_ T-](\d\d)[-_.]?(\d\d)[-_.]?(\d\d)(?!\d)", name)
        if match:
            return int(datetime(*map(int, match.groups())).timestamp()), "文件名时间"
    for item in (fmt, video):
        value = item.get("tags", {}).get("creation_time")
        if value:
            return round(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()), "视频创建时间"
    stat = path.stat()
    start = stat.st_mtime - duration
    if abs(stat.st_ctime - start) <= 5:
        return round(stat.st_ctime), "录制文件起止时间"
    return round(start), "文件时间估算"


def inspect_recording(path: Path) -> Recording:
    fmt, video, audio = _probe(path)
    duration = float(fmt["duration"])
    origin = float(fmt.get("start_time", 0))
    keys, dts, stamps = _read_keys(path, video["index"], origin)
    start, kind = _clock(path, fmt, video, duration, stamps)
    return Recording(path, duration, video, bool(audio), keys, dts, start, kind, origin)


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-xerror", "-y", *args], check=True)


def _counter_frames(rec, left, right, native):
    # 以 1920x1080 画面为基准，裁剪后才缩放。保留解码帧的实际时间戳。
    x, w, h = (90, 80, 30) if native else (400, 104, 40)
    vf = (f"crop=iw*{w}/1920:ih*{h}/1080:iw*{x}/1920:ih*4/1080,"
          "scale=104:40,format=gray,settb=AVTB,showinfo")
    # 无可信时间时只解码关键帧，快速寻找淘汰间隔，随后在候选时刻逐帧细查。
    window = (["-skip_frame", "nokey"] if right is None else
              ["-ss", f"{left:.6f}", "-t", f"{right-left:.6f}"])
    result = subprocess.run([
        FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "info", "-threads", "6",
        "-copyts", "-start_at_zero", *window,
        "-i", rec.path, "-map", f"0:{rec.video['index']}", "-vf", vf,
        "-fps_mode", "passthrough", "-f", "rawvideo", "-"
    ], capture_output=True, check=True)
    times = [int(s) / 1e6 for s in re.findall(rb"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:", result.stderr)]
    frame_size = 104 * 40
    if len(times) * frame_size != len(result.stdout):
        raise ValueError("淘汰栏的帧数与时间戳不符。")
    raw = result.stdout.translate(bytes(int(x >= 166) for x in range(256)))

    def pixels(base, x, width):
        rows = (base + y * 104 + x for y in range(6, 34))
        return int.from_bytes(b"".join(raw[i:i+width] for i in rows), "big")

    digits = [pixels(i, 60, 36) for i in range(0, len(raw), frame_size)]
    labels = [pixels(i, 2, 52) for i in range(0, len(raw), frame_size)]
    return times, digits, labels


def _counter_changes(rec, left, right, *, native=False):
    """检测左上角淘汰栏数字变化。没有直播放大层时可改读游戏原生计数器。"""
    times, digits, labels = _counter_frames(rec, left, right, native)
    margin = 1 if right is None else 5
    for i in range(margin, len(times)-margin):
        old, new = digits[i-1], digits[i]
        jump = (old ^ new).bit_count()
        if jump < 20 or not (50 < old.bit_count() < 500 and 50 < new.bit_count() < 500):
            continue
        if not 190 < labels[i].bit_count() < 600 or (labels[i-margin] ^ labels[i]).bit_count() > 115:
            continue
        if right is None:
            if jump >= 55:
                yield (times[i-1]+times[i])/2, jump
            continue
        noise = max((digits[i-4] ^ old).bit_count(), (digits[i+4] ^ new).bit_count())
        if jump > 1.2 * noise and (digits[i-4] ^ digits[i+4]).bit_count() >= 20:
            yield times[i], jump


def _unique_origin(markers, epochs):
    """多次计数变化必须支持同一开录时间，排除只有一两次巧合及多个相近候选。"""
    if min(len(markers), len(epochs)) < 5:
        return None
    votes = Counter(round(t - pos) for pos in markers for t in epochs)
    scores = {t: votes[t-1] + n + votes[t+1] for t, n in votes.items()}
    best = max(scores, key=scores.get)
    runner_up = max((n for t, n in scores.items() if abs(t - best) > 4), default=0)
    aligned = [pos for pos in markers if any(abs(t-best-pos) <= 1.5 for t in epochs)]
    if (len(aligned) >= max(5, len(markers) * 0.5)
            and aligned[-1] - aligned[0] >= 30 and scores[best] >= 2 * runner_up):
        return best
    return None


def match_by_intervals(rec, epochs):
    if len(epochs) < 5:
        return
    print("[INFO] 正在用画面中的淘汰间隔核对录制时间…")
    for native in (False, True):
        markers = [t for t, _ in _counter_changes(rec, 0, None, native=native)]
        start = _unique_origin(markers, epochs)
        if start is not None:
            rec.start, rec.clock = start, "画面淘汰间隔"
            print(f"[INFO] 对齐后的开录时间 {datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S}")
            return


def align_events(rec: Recording, matches: list[dict]) -> list[dict]:
    """用营地时间缩小搜索范围，再对齐计数器。相同秒的淘汰各用一次画面变化。"""
    events = sorted((e for m in matches for e in m["events"]), key=lambda e: e["event_ts"])
    timed = rec.clock in ("直播内嵌时间", "录制时间索引")
    radius = 2 if timed else 6
    groups = []
    for e in events:
        t = e["event_ts"].timestamp() - rec.start
        if e["type"] != "淘汰" or not 0 <= t < rec.duration:
            continue
        if not groups or t - groups[-1][-1][0] > 2 * radius or t - groups[-1][0][0] > 30:
            groups.append([])
        groups[-1].append((t, e))
    found = []
    native = False
    for index, group in enumerate(groups, 1):
        if index == 1 or index % 10 == 0 or index == len(groups):
            print(f"[INFO] 核对画面中的淘汰计数 {index}/{len(groups)}")
        left, right = max(0, group[0][0] - radius), min(rec.duration, group[-1][0] + radius)
        changes = list(_counter_changes(rec, left, right, native=native))
        if len(changes) < len(group):
            alternate = list(_counter_changes(rec, left, right, native=not native))
            if len(alternate) >= len(group):
                native = not native
                changes = alternate
        changes.sort(key=lambda x: -x[1])
        # 先选跳变最清晰的帧，再按时间配对，防止两次淘汰共用同一帧。
        selected = sorted(changes[:len(group)])
        if len(selected) != len(group):
            continue
        for (t, e), (stamp, _) in zip(group, selected):
            if abs(stamp - t) <= radius:
                found.append((stamp - t, e, stamp))

    hits = []
    if found:
        shift = statistics.median(x[0] for x in found)
        hits = [x for x in found if abs(x[0] - shift) < 1.25]
        if len(hits) >= 3:
            rec.start -= round(shift)
        for _, event, stamp in hits:
            event["hud_time"] = stamp
    count = sum(map(len, groups))
    print(f"[INFO] 画面已核对 {len(hits)}/{count} 次淘汰，其余事件按营地时间定位。")
    if not timed and (not count or len(hits) < max(1, count * 0.6)):
        raise ValueError("只有文件时间，画面与战绩未能可靠对齐。请选原片，或放回同名 .timing.json。")
    if count and not hits and rec.clock == "直播内嵌时间":
        raise ValueError("淘汰计数与战绩没有一处吻合，请检查游戏画面、营地账号或录制时段。")

    # 复用原脚本的事件筛选及区间合并，不改动直播回放的处理方式。
    spans, _ = preprocess_wonderful(matches, rec.start, rec.start + rec.duration,
                                    pad_before=BEFORE, pad_after=AFTER)
    if not spans:
        raise ValueError("这段录像内没有击倒或淘汰，已跳过投稿。")
    return _segments(rec, spans, events)


def _segments(rec, spans, events):
    segments = []
    for start, length in spans:
        end = start + length
        batch = [e for e in events if start <= e["event_ts"].timestamp() - rec.start <= end]
        for e in batch:
            if "hud_time" in e:
                start = min(start, max(0, e["hud_time"] - BEFORE))
                end = max(end, min(rec.duration, e["hud_time"] + AFTER))
        a = rec.keys[max(0, bisect.bisect_right(rec.keys, start) - 1)]
        idx = bisect.bisect_left(rec.keys, end)
        b = rec.keys[idx] if idx < len(rec.keys) else rec.duration
        if segments and a < segments[-1]["end"]:
            segments[-1]["end"] = max(segments[-1]["end"], b)
            segments[-1]["events"].extend(batch)
        else:
            if segments and a - segments[-1]["end"] < 1:
                segments[-1]["end"] = a
            segments.append(dict(start=a, end=b, events=batch))
    cursor = 0
    for seg in segments:
        duration = round(seg["end"] - seg["start"], 6)
        seg["file"] = f"clip_{int(rec.start + seg['start'])}_{round(duration)}.mp4"
        seg["edited_start"] = cursor
        seg["duration"] = duration
        cursor = round(cursor + duration, 6)
    return segments


def _cut(rec, seg, path, copy_video):
    duration = seg["duration"]
    start = seg["start"]
    args = ["-i", rec.path, "-map", f"0:{rec.video['index']}", "-map", "0:a:0?"]
    if copy_video:
        # 下一关键帧的解码时间可能早于显示时间，排除它以免在拼接处重复。
        stop = rec.decode_times.get(seg["end"], seg["end"]) - seg["start"]
        seek = ["-itsoffset", str(-start)] if start == rec.keys[0] else ["-ss", str(start)]
        _ffmpeg(*seek, *args, "-t", f"{stop:.6f}", "-c", "copy", "-movflags", "+faststart", path)
    else:
        # FLV 等容器直接跳到第一帧可能会跳过整个关键帧组，先预读再精确裁剪。
        seek = max(0, start - 3)
        if seek:
            args[:0] = ["-ss", str(seek)]
        _ffmpeg(*args, "-ss", f"{start-seek:.6f}", "-t", str(duration),
                "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "16", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", path)
    _, video, audio = _probe(path)
    if (abs(float(video.get("duration", 0)) - duration) > (0.005 if copy_video else 0.08)
            or abs(float(video.get("start_time", 0))) > 0.01
            or rec.audio and (not audio or abs(float(audio.get("duration", 0)) - duration) > 0.25)):
        raise ValueError(f"片段时长异常：{path.name}")


def _merge(rec, segments, folder, target):
    listing = folder / "input.ffconcat"
    listing.write_text("ffconcat version 1.0\n" + "".join(
        f"file '{s['file']}'\nduration {s['duration']:.6f}\n" for s in segments), encoding="ascii")
    args = ["-copyts", "-f", "concat", "-auto_convert", "0", "-i", listing]
    if rec.audio:
        # 从原音轨按实际切点一次性重建音频，避免累计 AAC 前导帧与接缝爆音。
        ranges = []
        for s in segments:
            if ranges and ranges[-1][1] == s["start"]:
                ranges[-1][1] = s["end"]
            else:
                ranges.append([s["start"], s["end"]])
        filters = [f"[1:a:0]atrim=start={a}:end={b},asetpts=N/SR/TB,"
                   f"afade=t=in:d=0.005,afade=t=out:st={b-a-.005:.6f}:d=0.005[a{i}]"
                   for i, (a, b) in enumerate(ranges)]
        filters.append("".join(f"[a{i}]" for i in range(len(ranges))) +
                       f"concat=n={len(ranges)}:v=0:a=1[aout]")
        graph = folder / "audio.ffgraph"
        graph.write_text(";".join(filters), encoding="ascii")
        args += ["-itsoffset", str(-rec.origin), "-i", rec.path, "-filter_complex_script", graph]
    args += ["-map", "0:v:0", "-c:v", "copy"]
    if rec.audio:
        args += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    _ffmpeg(*args, "-movflags", "+faststart", target)


def render(rec, segments, folder):
    """在独立工作目录制作成片。源视频无法按关键帧复制时统一转码，避免混合码流。"""
    target = folder / "clips_all.mp4"
    duration = sum(s["duration"] for s in segments)
    modes = [True, False] if rec.video["codec_name"] == "h264" else [False]
    for copy in modes:
        try:
            for i, seg in enumerate(segments, 1):
                print(f"[INFO] 导出 {i}/{len(segments)}  {seg['file']}")
                _cut(rec, seg, folder / seg["file"], copy)
            print(f"[INFO] 合并 {len(segments)} 段，共 {duration:.2f} 秒。")
            _merge(rec, segments, folder, target)
            _, v, a = _probe(target)
            if (abs(float(v.get("duration", 0)) - duration) > 0.12
                    or abs(float(v.get("start_time", 0))) > 0.01
                    or (v["width"], v["height"]) != (rec.video["width"], rec.video["height"])
                    or rec.audio and (not a or abs(float(a.get("duration", 0)) - duration) > 0.1)):
                raise ValueError("合并后音画时长或画面尺寸异常。")
            print("[INFO] 完整解码检查中…")
            _ffmpeg("-i", target, "-map", "0:v:0", "-map", "0:a:0?",
                    "-fps_mode", "passthrough", "-enc_time_base:v", "demux", "-f", "null", "-")
            return target
        except (ValueError, subprocess.CalledProcessError):
            if not copy:
                raise
            print("[WARN] 无法无损拼接，改用 H.264 重新编码。")
