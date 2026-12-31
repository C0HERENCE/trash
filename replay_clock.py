"""从少量计数变化估计营地事件到直播画面的延迟，供简介使用，不改变切点。"""
from processing_limits import run_stage
from pathlib import Path
from statistics import median
import subprocess
from types import SimpleNamespace

from local_media import FFMPEG, NO_WINDOW, _counter_changes


def _top(path):
    # 只定位画面起始行。信号较暗或存在非黑边框时，后续仍要通过计数一致性验证。
    result = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-threads", "2", "-filter_threads", "1",
                             "-ss", "2", "-i", path, "-frames:v", "1", "-vf", "scale=192:540,format=gray",
                             "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=12, creationflags=NO_WINDOW)
    pixels = result.stdout
    return next((y * 2 + 4 for y in range(120) if sum(v > 32 for v in pixels[y*192:(y+1)*192]) > 12), 4)


def consensus(deltas):
    """三个不同片段以上一致才采用，拒绝分散或双峰数据。"""
    if len(deltas) < 3:
        return None
    center = median(deltas)
    good = [v for v in deltas if abs(v - center) <= .85]
    if len(good) < 3 or len(good) * 3 < len(deltas) * 2:
        return None
    return round(median(good), 4)


def calibrate(folder: Path, index):
    """每场回放抽查少量单次淘汰。每个样本只用两条解码线程，不重编码或写入任何视频。"""
    candidates = []
    for name, row in sorted(index["clips"].items()):
        kills = [e for e in row["events"] if e["type"] == "淘汰" and not e.get("team") and not e.get("hud")]
        if len(kills) != 1 or not kills[0].get("event_id"):
            continue
        event = kills[0]
        t = event["time"] - row["origin"]
        if t >= 2 and row["duration"] - t >= 1:
            candidates.append((name, row, event, t))
    if len(candidates) < 3:
        return
    if len(candidates) > 7:
        probes = [round(i * (len(candidates) - 1) / 6) for i in range(7)]
        # 画面过渡可能刚好挡住计数器。已有部分证据时最多补看三处。
        fallback = [round(i * (len(candidates) - 1) / 6) for i in (1.5, 3.5, 5.5)]
        candidates = [candidates[i] for i in dict.fromkeys(probes + fallback)]
    top = None
    for name, *_ in candidates:
        if (folder / name).is_file():
            try:
                top = _top(folder / name)
                break
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    if top is None:
        return

    def measure(candidate):
        name, row, event, t = candidate
        path = folder / name
        if not path.is_file():
            return None
        try:
            rec = SimpleNamespace(path=path, video={"index": 0})
            left, right = max(0, t - 2.5), min(row["duration"], t + 5.0)
            changes = list(_counter_changes(rec, left, right, native=True, top=top, replay=True))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if len(changes) == 1:
            return event, changes[0][0] - t

    samples = [x for x in run_stage("clock", measure, candidates[:7]) if x]
    for candidate in candidates[7:]:
        if not samples or consensus([d for _, d in samples]) is not None:
            break
        result = measure(candidate)
        if result:
            samples.append(result)
    delay = consensus([d for _, d in samples])
    if delay is not None:
        index["delay"] = delay
        for event, delta in samples:
            if abs(delta - delay) <= .85:
                event["observed"] = round(event["time"] + delta, 6)
