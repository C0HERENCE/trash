import subprocess
import tempfile
import time
from pathlib import Path
import requests
from ui_language import tr

SESSION = requests.Session()
COOKIES = {}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Referer": "https://live.bilibili.com/",
    "Origin": "https://live.bilibili.com",
}
FFMPEG = "./bin/ffmpeg"
REQUEST_TIMEOUT = (10, 30)
REQUEST_RETRIES = 20
REQUEST_RETRY_DELAY_SECONDS = 2
FFMPEG_TIMEOUT_SECONDS = 300
FFMPEG_RW_TIMEOUT_US = 60_000_000
FFMPEG_RETRIES = 5
# 输出文件停滞多少秒视为 CDN 卡流，提前杀掉重试（不必等满 300s 硬超时）
FFMPEG_STALL_SECONDS = 90

def init(cookie_str : str, headers=None, ffmpeg_path=None):
    global COOKIES, HEADERS, FFMPEG
    COOKIES = dict(
        item.split("=", 1)
        for item in (p.strip() for p in cookie_str.replace("\n", " ").split(";"))
        if item and "=" in item
    )
    if headers:
        HEADERS.update(headers)
    if ffmpeg_path:
        FFMPEG = ffmpeg_path


def _get_json(url, retries=REQUEST_RETRIES, timeout=REQUEST_TIMEOUT):
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            r = SESSION.get(url, headers=HEADERS, cookies=COOKIES, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt == retries:
                break
            print(tr(f"[WARN] Bilibili request failed on attempt {attempt}/{retries}. Retrying in {REQUEST_RETRY_DELAY_SECONDS}s. {exc}",
                     f"[WARN] B 站请求失败（第 {attempt}/{retries} 次），{REQUEST_RETRY_DELAY_SECONDS} 秒后重试。{exc}"))
            time.sleep(REQUEST_RETRY_DELAY_SECONDS)
    raise RuntimeError(tr(f"Bilibili request failed: {url} err={last_exc}", f"B 站请求失败。{url} err={last_exc}"))

def get_replay_list(page=1, page_size=20):
    url = f"https://api.live.bilibili.com/xlive/app-blink/v1/anchorVideo/AnchorGetReplayList?page={page}&page_size={page_size}"
    data = _get_json(url)
    return [{"live_key": x["live_key"], "start_time": x["start_time"], "end_time": x["end_time"]}
            for x in data["data"]["replay_info"]]

def get_streams(live_info):
    url = "https://api.live.bilibili.com/xlive/app-blink/v1/anchorVideo/GetSliceStream?live_key={}&start_time={}&end_time={}".format(
        live_info["live_key"], live_info["start_time"], live_info["end_time"]
    )
    data = _get_json(url)
    return data["data"]["list"]

def cut_hls_segment(m3u8_url, start, duration, output_path, timeout=FFMPEG_TIMEOUT_SECONDS, stall_seconds=FFMPEG_STALL_SECONDS):
    args = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
    args += ["-rw_timeout", str(FFMPEG_RW_TIMEOUT_US)]
    args += ["-ss", str(start), "-i", m3u8_url, "-t", str(duration)]
    args += ["-c", "copy", "-movflags", "+faststart"]
    args += [output_path]
    clip_name = Path(output_path).name
    out_path = Path(output_path)
    last_exc = None
    for attempt in range(1, FFMPEG_RETRIES + 1):
        print(tr(
            f"[INFO] Exporting clip {clip_name} attempt={attempt}/{FFMPEG_RETRIES} "
            f"start={start:.3f}s duration={duration:.3f}s timeout={timeout}s stall={stall_seconds}s",
            f"[INFO] 正在导出片段 {clip_name}（第 {attempt}/{FFMPEG_RETRIES} 次）"
            f"起点 {start:.3f} 秒，时长 {duration:.3f} 秒，超时 {timeout} 秒，停滞上限 {stall_seconds} 秒"
        ))
        started_at = time.monotonic()
        proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="ignore",
        )
        # 等待时也要排空 stderr，否则 FFmpeg 可能因管道写满而停滞。
        last_size = -1
        last_grow = started_at
        while True:
            try:
                _, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                try:
                    size = out_path.stat().st_size
                except OSError:
                    size = last_size
                if size != last_size:
                    last_size = size
                    last_grow = now
                if now - started_at >= timeout:
                    last_exc = RuntimeError(tr(f"FFmpeg clip export timed out after {timeout}s.",
                                               f"ffmpeg 裁剪超时（{timeout}s）"))
                elif now - last_grow >= stall_seconds:
                    last_exc = RuntimeError(tr(f"No FFmpeg output for {stall_seconds}s. The stream may have stalled.",
                                               f"ffmpeg 输出停滞超过 {stall_seconds}s，提前重试"))
                else:
                    continue
                proc.kill()
                proc.communicate()
                break
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
            if proc.returncode == 0:
                elapsed = time.monotonic() - started_at
                print(tr(f"[INFO] Exported {clip_name} elapsed={elapsed:.1f}s",
                         f"[INFO] 已导出片段 {clip_name}，耗时 {elapsed:.1f} 秒。"))
                return
            last_exc = RuntimeError(tr(f"FFmpeg could not export the clip: {(stderr or '').strip()}",
                                       f"ffmpeg 裁剪失败: {(stderr or '').strip()}"))
            break
        elapsed = time.monotonic() - started_at
        if attempt < FFMPEG_RETRIES:
            print(tr(f"[WARN] Export failed for {clip_name} attempt={attempt}/{FFMPEG_RETRIES} elapsed={elapsed:.1f}s err={last_exc}",
                     f"[WARN] 片段 {clip_name} 导出失败（第 {attempt}/{FFMPEG_RETRIES} 次），耗时 {elapsed:.1f} 秒。{last_exc}"))
            time.sleep(REQUEST_RETRY_DELAY_SECONDS)
    raise RuntimeError(str(last_exc))


def concat_mp4_segments(input_paths, output_path, timeout=FFMPEG_TIMEOUT_SECONDS):
    if not input_paths:
        raise RuntimeError(tr("No video segments to join.",
                              "没有可拼接的片段。"))
    if len(input_paths) == 1:
        src = Path(input_paths[0]).resolve()
        dst = Path(output_path).resolve()
        if src != dst:
            dst.write_bytes(src.read_bytes())
        return

    output_path = str(Path(output_path).resolve())
    with tempfile.TemporaryDirectory(prefix="bili_concat_") as tmp_dir:
        list_path = Path(tmp_dir) / "concat_list.txt"
        list_path.write_text(
            "\n".join(f"file '{Path(p).resolve().as_posix()}'" for p in input_paths),
            encoding="utf-8",
        )

        copy_args = [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-c", "copy", "-movflags", "+faststart", output_path,
        ]
        proc = subprocess.run(copy_args, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
        if proc.returncode == 0:
            return

        fallback_args = [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-c:v", "libx264", "-preset", "veryfast",
            "-c:a", "aac", "-movflags", "+faststart", output_path,
        ]
        proc = subprocess.run(fallback_args, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
        if proc.returncode == 0:
            return

        stderr = (proc.stderr or "").strip()
        raise RuntimeError(tr(f"FFmpeg could not join the segments: {stderr}",
                              f"ffmpeg 拼接失败: {stderr}"))
