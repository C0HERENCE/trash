"""收稿后将单 P 回放加入指定小节。可独立按 BV 号补加，不上传视频。"""
import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path

import requests

from ui_language import tr
from .bili_auth import cookie_str_from_credential, load_credential


BASE = "https://member.bilibili.com/x2/creative/web/season/"
HEADERS = {"Referer": "https://member.bilibili.com/platform/upload-manager/ep",
           "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _get(url, headers, **params):
    response = requests.get(url, params=params, headers=headers, timeout=12, allow_redirects=False)
    response.raise_for_status()
    payload = response.json()
    if url == BASE + "aid" and payload["code"] == -404:
        return None  # 稿件尚未加入合集
    if payload["code"] != 0:
        raise ValueError(f"Bilibili lookup failed with code {payload['code']}")
    return payload["data"]


def _join(config, credential, title, aid, bvid, cid, check):
    if not credential or not credential.bili_jct or str(credential.dedeuserid) != str(config["mid"]):
        raise ValueError("Sign in to the configured Bilibili upload account.")
    if not re.fullmatch(r"回放\s*\d{4}年\d{1,2}月\d{1,2}日", title):
        raise ValueError("The title does not match the replay title format.")
    datetime.strptime(title[2:].strip(), "%Y年%m月%d日")
    if not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid) or aid <= 0 or cid <= 0:
        raise ValueError("The submission receipt is missing a valid ID.")
    section_id = int(config["section_id"])
    headers = {**HEADERS, "Cookie": cookie_str_from_credential(credential)}

    def contains():
        data = _get(BASE + "section", headers, id=section_id)
        section = data["section"]
        if (section["id"] != section_id or section["seasonId"] != config["season_id"]
                or section["title"] != config["title"]):
            raise ValueError("The collection or section does not match the template.")
        return any(ep["bvid"] == bvid and ep["aid"] == aid for ep in data["episodes"])

    if contains():
        print(tr(f"[OK] {bvid} already belongs to section {section_id}. Skipping duplicate entry.",
                 f"[OK] {bvid} 已在合集小节 {section_id} 中，跳过重复添加。"))
        return
    if _get(BASE + "aid", headers, id=aid) is not None:
        raise ValueError("This video already belongs to a collection and was left in place.")
    if check:
        print(tr(f"[INFO] {bvid} can be added to section {section_id}. Check only. No changes made.",
                 f"[INFO] {bvid} 可以加入合集小节 {section_id}。本次仅检查，未做更改。"))
        return

    # 与创作中心的普通单 P 投稿一致。响应不确定时只回读，不重复提交。
    csrf = credential.bili_jct
    body = {"sectionId": section_id, "episodes": [{"aid": aid, "cid": cid, "title": title}], "csrf": csrf}
    try:
        response = requests.post(BASE + "section/episodes/add", headers=headers, params={"csrf": csrf},
                                 json=body, timeout=15, allow_redirects=False)
        response.raise_for_status()
        code = response.json()["code"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        code = "no valid response"
    for delay in (0, 1, 3):
        if delay:
            time.sleep(delay)
        try:
            if contains():
                print(tr(f"[OK] Verified that {bvid} was added to section {section_id}.",
                         f"[OK] 已确认 {bvid} 加入合集小节 {section_id}。"))
                return
        except requests.RequestException:
            continue
    raise ValueError(f"Could not verify the new episode. Bilibili returned {code}.")


def add_replay(template, credential, title, result, cid, *, check=False):
    """归集失败单独报告，不能触发换线、重传或覆盖原有上传回执。"""
    bvid = result.get("bvid") or ""
    try:
        config = template.get("replay_section")
        if not config or config.get("enabled") is not True:
            return True
        _join(config, credential, title, int(result["aid"]), bvid, int(cid), check)
        return True
    except Exception as exc:
        # 网络异常的原始文本可能包含带 CSRF 的请求 URL。
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(tr(f"[WARN] Could not verify collection membership for {bvid}: {reason}. Do not upload again.",
                 f"[WARN] 无法确认 {bvid} 是否已加入合集（{reason}）。请勿重复投稿。"))
        if not check and bvid:
            print(tr(fr"[INFO] Retry adding to the collection later with venv\Scripts\python.exe -m bilibili.replay_section {bvid}",
                     fr"[INFO] 稍后可用此命令补加合集：venv\Scripts\python.exe -m bilibili.replay_section {bvid}"))
        return False


def main():
    parser = argparse.ArgumentParser(description="Add a published replay to its configured Bilibili collection section.")
    parser.add_argument("bvid", help="BV ID of a published replay")
    parser.add_argument("--check", action="store_true", help="Check membership without changing the collection")
    args = parser.parse_args()
    template = json.loads(Path("bilibili/upload_template.json").read_text(encoding="utf-8"))
    config = template.get("replay_section") or {}
    if config.get("enabled") is not True:
        parser.error("Replay collection updates are disabled in the template.")
    try:
        video = _get("https://api.bilibili.com/x/web-interface/view", HEADERS, bvid=args.bvid)
        if (video["bvid"] != args.bvid or video["owner"]["mid"] != config["mid"]
                or len(video["pages"]) != 1):
            parser.error("Only single-part replays owned by this account are eligible.")
        ok = add_replay(template, load_credential(), video["title"], video,
                        video["pages"][0]["cid"], check=args.check)
        return 0 if ok else 1
    except (requests.RequestException, ValueError, TypeError, KeyError):
        parser.error("Could not verify the submission. Check the BV ID and review status.")


if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    raise SystemExit(main())
