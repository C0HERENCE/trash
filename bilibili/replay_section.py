"""收稿后将单 P 回放加入指定小节。可独立按 BV 号补加，不上传视频。"""
import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path

import requests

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
        raise ValueError(f"查询失败，B 站返回 {payload['code']}")
    return payload["data"]


def _join(config, credential, title, aid, bvid, cid, check):
    if not credential or not credential.bili_jct or str(credential.dedeuserid) != str(config["mid"]):
        raise ValueError("未登录指定投稿账号")
    if not re.fullmatch(r"回放\s*\d{4}年\d{1,2}月\d{1,2}日", title):
        raise ValueError("标题不符合回放格式")
    datetime.strptime(title[2:].strip(), "%Y年%m月%d日")
    if not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid) or aid <= 0 or cid <= 0:
        raise ValueError("投稿回执缺少有效编号")
    section_id = int(config["section_id"])
    headers = {**HEADERS, "Cookie": cookie_str_from_credential(credential)}

    def contains():
        data = _get(BASE + "section", headers, id=section_id)
        section = data["section"]
        if (section["id"] != section_id or section["seasonId"] != config["season_id"]
                or section["title"] != config["title"]):
            raise ValueError("合集或小节与模板不符")
        return any(ep["bvid"] == bvid and ep["aid"] == aid for ep in data["episodes"])

    if contains():
        print(f"[OK] {bvid} 已在「{config['title']}」，跳过重复添加。")
        return
    if _get(BASE + "aid", headers, id=aid) is not None:
        raise ValueError("稿件已有合集归属，未移动")
    if check:
        print(f"[INFO] {bvid} 可加入「{config['title']}」，仅检查，未写入。")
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
        code = "未收到有效响应"
    for delay in (0, 1, 3):
        if delay:
            time.sleep(delay)
        try:
            if contains():
                print(f"[OK] 已核实 {bvid} 加入「{config['title']}」。")
                return
        except requests.RequestException:
            continue
    raise ValueError(f"未查到新增单集，添加接口返回 {code}")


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
        print(f"[WARN] {bvid} 归集未确认：{reason}。请勿重新上传。")
        if not check and bvid:
            print(fr"[INFO] 稍后仅补加合集：venv\Scripts\python.exe -m bilibili.replay_section {bvid}")
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bvid", help="已发布的回放 BV 号")
    parser.add_argument("--check", action="store_true", help="只检查，不更改合集")
    args = parser.parse_args()
    template = json.loads(Path("bilibili/upload_template.json").read_text(encoding="utf-8"))
    config = template.get("replay_section") or {}
    if config.get("enabled") is not True:
        parser.error("模板未启用回放归集")
    try:
        video = _get("https://api.bilibili.com/x/web-interface/view", HEADERS, bvid=args.bvid)
        if (video["bvid"] != args.bvid or video["owner"]["mid"] != config["mid"]
                or len(video["pages"]) != 1):
            parser.error("只能补加本账号的单 P 回放")
        ok = add_replay(template, load_credential(), video["title"], video,
                        video["pages"][0]["cid"], check=args.check)
        return 0 if ok else 1
    except (requests.RequestException, ValueError, TypeError, KeyError):
        parser.error("无法核实稿件，请检查 BV 号及审核状态")


if __name__ == "__main__":
    raise SystemExit(main())
