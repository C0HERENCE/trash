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
from clip_labels import AFTER, BEFORE, CLIP_MODES, clip_filename
from super_highlights import select_events
from super_settings import load_settings
from processing_limits import run_stage, limit
from ui_language import tr

BIN = Path(__file__).resolve().parent / "bin"
PROBE = BIN / "ffprobe.exe"
FFMPEG = BIN / "ffmpeg.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class Recording:
    path: Path
    duration: float
    video: dict
    audio: bool
    keys: list[float]
    decode_times: dict[float, float]
    start: float
    clock: str
    origin: float = 0.0
    calibration: dict | None = None


def _probe(path):
    data = json.loads(subprocess.check_output([
        PROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", path
    ], creationflags=NO_WINDOW))
    video = next((s for s in data["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    if not video or float(data["format"].get("duration", 0)) <= 0:
        raise ValueError(tr(f"Cannot read the video or its duration. Check that recording has finished: {path.name}",
                            f"无法读取视频或时长，请确认 {path.name} 已录制完成。"))
    return data["format"], video, audio


def _read_keys(path, stream, origin):
    # 只读关键帧开头的直播 SEI。录屏工具会保留采集时间 pts 和推流时间 ts。
    keys, decode_times, stamps = [], {}, []
    cmd = [PROBE, "-v", "error", "-select_streams", str(stream),
           "-show_entries", "packet=pts_time,dts_time,pos,size,flags", "-of", "compact=p=0", path]
    with path.open("rb") as src, subprocess.Popen(cmd, stdout=subprocess.PIPE, creationflags=NO_WINDOW) as proc:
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
        raise ValueError(tr("No usable keyframes found. Check the source video.", "没有找到可用的关键帧，请检查原片。"))
    return keys, decode_times, stamps


def _clock(path, fmt, video, duration, stamps):
    if len(stamps) >= 2:
        if max(stamps) - min(stamps) > 3:
            raise ValueError(tr("The stream timestamps are discontinuous. Select an unedited, continuous recording.",
                                "录像时间戳不连续，请选择未剪辑的连续录像。"))
        return round(statistics.median(stamps)), "直播内嵌时间"
    sidecar = path.with_suffix(".timing.json")
    if sidecar.is_file():
        data = json.loads(sidecar.read_text(encoding="utf-8-sig"))
        if (data.get("file", path.name) != path.name or
                abs(data.get("duration_ms", 0) / 1000 - duration) > 2):
            raise ValueError(tr("The timing.json file does not match this video. Check the source recording.",
                                "时间索引文件 .timing.json 与录像不匹配，请检查原片。"))
        anchors = [(a["sei"] - a["ms"]) / 1000 for a in data.get("anchors", []) if a.get("sei")]
        if anchors:
            if max(anchors) - min(anchors) > 3:
                raise ValueError(tr("The recording time index has gaps. Automatic alignment failed.",
                                    "录像时间索引不连续，无法自动校时。"))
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


def inspect_recording(path: Path, *, manual=False) -> Recording:
    fmt, video, audio = _probe(path)
    duration = float(fmt["duration"])
    origin = float(fmt.get("start_time", 0))
    keys, dts, stamps = _read_keys(path, video["index"], origin)
    start, kind = (0, "手动校准") if manual else _clock(path, fmt, video, duration, stamps)
    return Recording(path, duration, video, bool(audio), keys, dts, start, kind, origin)


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-xerror", "-y", *args],
                   check=True, creationflags=NO_WINDOW)


def _counter_frames(rec, left, right, native, top=4, *, replay=False):
    # 以 1920x1080 画面为基准，裁剪后才缩放。保留解码帧的实际时间戳。
    x, w, h = (90, 80, 30) if native else (400, 104, 40)
    vf = (f"crop=iw*{w}/1920:ih*{h}/1080:iw*{x}/1920:ih*{top}/1080,"
          "scale=104:40,format=gray,settb=AVTB,showinfo")
    # 无可信时间时只解码关键帧，快速寻找淘汰间隔，随后在候选时刻逐帧细查。
    window = (["-skip_frame", "nokey"] if right is None else
              ["-ss", f"{left:.6f}", "-t", f"{right-left:.6f}"])
    result = subprocess.run([
        FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "info", "-threads", "2" if replay else "6",
        *(["-filter_threads", "1", "-skip_frame", "noref"] if replay else []),
        "-copyts", "-start_at_zero", *window,
        "-i", rec.path, "-map", f"0:{rec.video['index']}", "-vf", vf,
        "-fps_mode", "passthrough", "-f", "rawvideo", "-"
    ], capture_output=True, check=True, creationflags=NO_WINDOW)
    times = [int(s) / 1e6 for s in re.findall(rb"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:", result.stderr)]
    frame_size = 104 * 40
    if len(times) * frame_size != len(result.stdout):
        raise ValueError(tr("The elimination counter frame count does not match the timestamps.",
                            "淘汰计数区域的画面帧数与时间戳数量不一致。"))
    raw = result.stdout.translate(bytes(int(x >= 166) for x in range(256)))

    def pixels(base, x, width):
        rows = (base + y * 104 + x for y in range(6, 34))
        return int.from_bytes(b"".join(raw[i:i+width] for i in rows), "big")

    digits = [pixels(i, 52 if replay and native else 60, 29 if replay and native else 36)
              for i in range(0, len(raw), frame_size)]
    labels = [pixels(i, 2, 52) for i in range(0, len(raw), frame_size)]
    return times, digits, labels


def _counter_changes(rec, left, right, *, native=False, top=4, replay=False):
    """检测左上角淘汰栏数字变化。没有直播放大层时可改读游戏原生计数器。"""
    times, digits, labels = _counter_frames(rec, left, right, native, top, replay=replay)
    margin = 1 if right is None else 5
    for i in range(margin, len(times)-margin):
        old, new = digits[i-1], digits[i]
        jump = (old ^ new).bit_count()
        low, high = (24, 180) if replay and native else (50, 500)
        if jump < 20 or not (low < old.bit_count() < high and low < new.bit_count() < high):
            continue
        if replay and native:
            # 直播横屏有黑边，原生“淘汰”字形比放大的 HUD 小。排除遮罩闪烁。
            if not 100 < labels[i].bit_count() < 285 or (labels[i-margin] ^ labels[i]).bit_count() > 42:
                continue
            if (labels[i+margin] ^ labels[i]).bit_count() > 42:
                continue
        elif not 190 < labels[i].bit_count() < 600 or (labels[i-margin] ^ labels[i]).bit_count() > 115:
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
    print(tr("[INFO] Checking recording time against the intervals between on-screen eliminations...",
             "[提示] 正在根据画面中的淘汰间隔核对录制时间…"))
    for native in (False, True):
        markers = [t for t, _ in _counter_changes(rec, 0, None, native=native)]
        start = _unique_origin(markers, epochs)
        if start is not None:
            rec.start, rec.clock = start, "画面淘汰间隔"
            print(f"{tr('[INFO] Aligned start time', '[提示] 校准后的开录时间')} {datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S}")
            return


def _align_counter(rec, matches):
    """用营地时间缩小搜索范围，再对齐计数器。相同秒的淘汰各用一次画面变化。"""
    # 团竞使用另一种计分板，不能把普通模式的 HUD 识别结果套在团竞上。
    events = sorted((e for m in matches if not m.get("team") for e in m["events"]), key=lambda e: e["event_ts"])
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
    def scan(group, mode):
        left, right = max(0, group[0][0] - radius), min(rec.duration, group[-1][0] + radius)
        return list(_counter_changes(rec, left, right, native=mode))

    # Preserve the adaptive counter mode: if an earlier group changed it, retry
    # the prefetched group in the newly preferred mode before matching frames.
    width = limit("clock")
    for offset in range(0, len(groups), width):
        batch = groups[offset:offset + width]
        initial = native
        prefetched = run_stage("clock", lambda g: scan(g, initial), batch)
        for index, (group, first) in enumerate(zip(batch, prefetched), offset + 1):
            if index == 1 or index % 10 == 0 or index == len(groups):
                print(f"{tr('[INFO] Checking the on-screen elimination counter', '[提示] 正在核对画面中的淘汰计数')} {index}/{len(groups)}")
            changes = first if native == initial else scan(group, native)
            if len(changes) < len(group):
                alternate = first if native != initial else scan(group, not native)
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
    print(tr(f"[INFO] Verified {len(hits)}/{count} eliminations on screen. Other events use Camp timestamps.",
             f"[提示] 已通过画面核实 {len(hits)}/{count} 次淘汰，其余事件使用营地时间。"))
    if not timed and not count and any(m.get("team") for m in matches):
        raise ValueError(tr("Team Deathmatch uses a different counter. Use manual calibration, embedded timestamps "
                            "or a matching .timing.json file.",
                            "团竞的计数方式不同。请手动校准，或使用录像内嵌时间戳或对应的 .timing.json 文件。"))
    if not timed and (not count or len(hits) < max(1, count * 0.6)):
        raise ValueError(tr("File timestamps alone could not align the matches. Select the original video or restore "
                            "its .timing.json file.",
                            "仅凭文件时间无法对齐战绩，请选择原片或恢复对应的 .timing.json 文件。"))
    if count and not hits and rec.clock == "直播内嵌时间":
        raise ValueError(tr("No counter changes matched the Camp events. Check the game footage, Camp account and recording time.",
                            "画面中的淘汰计数变化与营地事件不符，请检查游戏画面、营地账号和录制时间。"))


def align_events(rec: Recording, matches: list[dict], *, mode="all", settings=None, timing=None) -> list[dict]:
    if mode not in CLIP_MODES:
        raise ValueError(tr("Invalid local clip mode.", "本地视频剪辑模式无效。"))
    if mode == "super" and settings is None:
        settings = load_settings()
    if mode == "super":
        matches = [m for m in matches if settings["team" if m.get("team") else "classic"]["enabled"]]
    if rec.clock != "手动校准":
        _align_counter(rec, matches)

    # 淘汰计数包含人机。校时后才筛选，合并区间和最终切点必须使用同一批事件。
    selected = []
    for match in matches:
        batch = [e for e in match["events"]
                 if (mode != "human" or e.get("target_is_ai") is False)
                 and 0 <= e["event_ts"].timestamp() - rec.start < rec.duration]
        if mode == "super":
            batch = select_events(batch, settings, team=match.get("team", False))
        elif timing:
            timing.apply(batch)
        if batch:
            selected.append({**match, "events": batch})
    if not selected and mode == "human":
        raise ValueError(tr("No knockdowns or eliminations of human players in this video. Upload skipped.",
                            "这段录像中没有击倒或淘汰真人的记录，已跳过投稿。"))
    spans, _ = preprocess_wonderful(selected, rec.start, rec.start + rec.duration,
                                   pad_before=BEFORE, pad_after=AFTER, include_events=True)
    if not spans:
        if mode == "super":
            raise ValueError(tr("No events matched your epic shots filters. Upload skipped. Adjust the rules in Settings.",
                                "没有事件符合「超级精彩击杀」筛选条件，已跳过投稿。可在设置中调整规则。"))
        raise ValueError(tr("No knockdowns or eliminations in this video. Upload skipped.",
                            "这段录像中没有击倒或淘汰记录，已跳过投稿。"))
    return _segments(rec, spans)


def _segments(rec, spans):
    segments = []
    for span in spans:
        start, end, batch = span["start"], span["end"], span["events"]
        for e in batch:
            if "hud_time" in e:
                start = min(start, max(0, e["hud_time"] - e.get("pad_before", BEFORE)))
                end = max(end, min(rec.duration, e["hud_time"] + e.get("pad_after", AFTER)))
        a = rec.keys[max(0, bisect.bisect_right(rec.keys, start) - 1)]
        idx = bisect.bisect_left(rec.keys, end)
        b = rec.keys[idx] if idx < len(rec.keys) else rec.duration
        if segments and a < segments[-1]["end"]:
            segments[-1]["start"] = min(segments[-1]["start"], a)
            segments[-1]["end"] = max(segments[-1]["end"], b)
            segments[-1]["events"].extend(batch)
        else:
            if segments and a - segments[-1]["end"] < 1:
                segments[-1]["end"] = a
            segments.append(dict(start=a, end=b, events=batch))
    cursor = 0
    for seg in segments:
        duration = round(seg["end"] - seg["start"], 6)
        seg["file"] = clip_filename(rec.start + seg["start"], duration, seg["events"])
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
        raise ValueError(tr(f"Unexpected clip duration: {path.name}", f"片段 {path.name} 的时长异常。"))


def _merge(rec, segments, folder, target):
    listing = folder / "input.ffconcat"
    listing.write_text("ffconcat version 1.0\n" + "".join(
        f"file '{s['file']}'\nduration {s['duration']:.6f}\n" for s in segments), encoding="utf-8")
    # 清单仅包含上面生成的片段名。concat 默认只接受 ASCII 文件名。
    args = ["-copyts", "-f", "concat", "-safe", "0", "-auto_convert", "0", "-i", listing]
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
            def cut_segment(seg):
                _cut(rec, seg, folder / seg["file"], copy)

            if len({s["file"] for s in segments}) != len(segments):
                raise ValueError(tr("Duplicate clip names.", "存在同名片段，请调整剪辑时长。"))
            run_stage("local" if copy else "encode", cut_segment, segments,
                      progress=lambda i, n: print(tr(f"[INFO] Exported {i}/{n}", f"[提示] 已导出片段 {i}/{n}")))
            print(tr(f"[INFO] Merging {len(segments)} clips ({duration:.2f} seconds).",
                     f"[提示] 正在合并 {len(segments)} 个片段，共 {duration:.2f} 秒。"))
            _merge(rec, segments, folder, target)
            _, v, a = _probe(target)
            if (abs(float(v.get("duration", 0)) - duration) > 0.12
                    or abs(float(v.get("start_time", 0))) > 0.01
                    or (v["width"], v["height"]) != (rec.video["width"], rec.video["height"])
                    or rec.audio and (not a or abs(float(a.get("duration", 0)) - duration) > 0.1)):
                raise ValueError(tr("Unexpected audio duration, video duration or frame size after merging.",
                                    "合并后音频时长、视频时长或画面尺寸异常。"))
            print(tr("[INFO] Decoding the full video to verify it...", "[提示] 正在解码整段成片，检查能否正常播放…"))
            _ffmpeg("-i", target, "-map", "0:v:0", "-map", "0:a:0?",
                    "-fps_mode", "passthrough", "-enc_time_base:v", "demux", "-f", "null", "-")
            return target
        except (ValueError, subprocess.CalledProcessError):
            if not copy:
                raise
            print(tr("[WARN] Could not merge without re-encoding. Retrying with H.264.",
                     "[提示] 无法直接合并片段，正在改用 H.264 重新编码。"))
