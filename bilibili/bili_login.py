import argparse
import os
import tempfile
import time
import webbrowser
from urllib.parse import parse_qs, urlparse

import qrcode
from console_output import supports_qr_blocks
from ui_language import tr
from bilibili_api import Credential, login_v2, sync, user
from bilibili_api.utils.network import (
    HEADERS,
    get_bili_ticket,
    get_buvid,
    get_client,
)

from bilibili.bili_auth import (
    BILI_LOGIN_INFO,
    save_credential,
    write_cookie_file,
    cookie_str_from_credential,
    load_credential,
    refresh_credential,
)


def _render_half_block(matrix) -> str:
    lines = []
    height = len(matrix)
    width = len(matrix[0]) if height else 0
    for y in range(0, height, 2):
        upper = matrix[y]
        lower = matrix[y + 1] if y + 1 < height else [False] * width
        row = []
        for u, l in zip(upper, lower):
            if u and l:
                row.append("\u2588")
            elif u and not l:
                row.append("\u2580")
            elif (not u) and l:
                row.append("\u2584")
            else:
                row.append(" ")
        lines.append("".join(row))
    return "\n".join(lines)


def _print_qr(link: str) -> None:
    qr = qrcode.QRCode(border=1)
    qr.add_data(link)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    if supports_qr_blocks():
        print(_render_half_block(matrix))
    else:
        for row in matrix:
            print("".join("##" if cell else "  " for cell in row))


def _open_qr_image(qr_login: login_v2.QrCodeLogin) -> None:
    picture = qr_login.get_qrcode_picture()
    if not picture:
        return
    temp_path = os.path.join(tempfile.gettempdir(), "bili_qrcode.png")
    picture.to_file(temp_path)
    try:
        os.startfile(temp_path)  # type: ignore[attr-defined]
    except Exception:
        webbrowser.open(temp_path)


_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"


def _first_cookie(cookies: dict, *names) -> str:
    for name in names:
        value = cookies.get(name)
        if value:
            return str(value)
    return ""


def _from_query(url: str, name: str) -> str:
    if not url or "?" not in url:
        return ""
    try:
        qs = parse_qs(urlparse(url).query)
    except Exception:
        return ""
    values = qs.get(name)
    return str(values[0]) if values else ""


def _credential_from_poll(resp) -> Credential:
    body = resp.json() or {}
    data = body.get("data") or {}
    url = str(data.get("url") or "")
    refresh_token = str(data.get("refresh_token") or "")
    cookies = dict(resp.cookies or {})
    sessdata = _first_cookie(cookies, "SESSDATA", "sessdata") or _from_query(url, "SESSDATA")
    bili_jct = _first_cookie(cookies, "bili_jct") or _from_query(url, "bili_jct")
    dedeuserid = _first_cookie(cookies, "DedeUserID", "dedeuserid") or _from_query(url, "DedeUserID")
    return Credential(
        sessdata=sessdata,
        bili_jct=bili_jct,
        dedeuserid=dedeuserid,
        buvid3=_first_cookie(cookies, "buvid3"),
        buvid4=_first_cookie(cookies, "buvid4"),
        ac_time_value=refresh_token,
    )


def _qr_login(no_open: bool, *, on_qr=None, on_status=None, cancel=None) -> Credential:
    qr_login = login_v2.QrCodeLogin()
    if on_qr:
        # The library uses fixed temporary filenames. Isolate them in this
        # desktop worker and release the images before waiting for a scan.
        previous_dir = tempfile.tempdir
        try:
            with tempfile.TemporaryDirectory(dir=".", prefix=".bili-qr-") as folder:
                tempfile.tempdir = os.path.abspath(folder)
                sync(qr_login.generate_qrcode())
        finally:
            tempfile.tempdir = previous_dir
    else:
        sync(qr_login.generate_qrcode())

    link = getattr(qr_login, "_QrCodeLogin__qr_link", "")
    if on_qr:
        on_qr(qr_login.get_qrcode_picture().content)
        if cancel and cancel.is_set():
            raise InterruptedError("Sign-in cancelled.")
    elif link:
        print(tr("[INFO] Scan the QR code with Bilibili app to login.", "[INFO] 请用哔哩哔哩客户端扫码登录。"))
        _print_qr(link)
        if not no_open:
            try:
                webbrowser.open(link)
            except Exception:
                _open_qr_image(qr_login)
    else:
        print(tr("[INFO] Scan the QR code with Bilibili app to login.", "[INFO] 请用哔哩哔哩客户端扫码登录。"))
        print(qr_login.get_qrcode_terminal())
        if not no_open:
            _open_qr_image(qr_login)

    client = get_client()
    buvid3, buvid4 = sync(get_buvid())
    ticket, ticket_expires = sync(get_bili_ticket(Credential()))
    request_cookies = {
        "buvid3": buvid3,
        "buvid4": buvid4,
        "opus-goback": "1",
        "bili_ticket": ticket,
        "bili_ticket_expires": ticket_expires,
    }
    request_headers = HEADERS.copy()
    qr_key = getattr(qr_login, "_QrCodeLogin__qr_key", "")
    if not qr_key:
        raise RuntimeError("无法获取二维码标识，请检查 bilibili-api-python 版本。")

    previous = None
    while not (cancel and cancel.is_set()):
        resp = sync(
            client.request(
                method="GET",
                url=_POLL_URL,
                params={"qrcode_key": qr_key, "source": "main-fe-header"},
                headers=request_headers,
                cookies=request_cookies,
            )
        )
        data = (resp.json() or {}).get("data") or {}
        code = data.get("code", -1)
        if code in (86101, 86090):
            if on_status and previous != code:
                on_status("scanned" if code == 86090 else "waiting")
            previous = code
            if cancel:
                cancel.wait(1)
            else:
                time.sleep(1)
            continue
        if code == 86038:
            raise RuntimeError("QR code expired. Please retry.")
        if code == 0:
            if on_status:
                on_status("confirming")
            cred = _credential_from_poll(resp)
            if not cred.sessdata:
                raise RuntimeError("登录成功但未获取到完整凭证，请重试。")
            return cred
        raise RuntimeError("未能确认 B 站登录状态，请重新扫码。")
    raise InterruptedError("Sign-in cancelled.")


def _extract_videos(data, max_items=5):
    if not isinstance(data, dict):
        return []
    for key in ("list", "data"):
        block = data.get(key)
        if isinstance(block, dict) and "vlist" in block:
            return block.get("vlist")[:max_items]
    if "vlist" in data:
        return data.get("vlist")[:max_items]
    if "videos" in data:
        return data.get("videos")[:max_items]
    return []


def _print_profile(credential: Credential) -> None:
    try:
        info = sync(user.get_self_info(credential))
    except Exception:
        print(tr("[WARN] Unable to fetch user profile info.", "[WARN] 无法获取用户资料。"))
        return

    uid = None
    name = None
    if isinstance(info, dict):
        uid = info.get("mid") or info.get("uid")
        name = info.get("name") or info.get("uname") or info.get("username")
        if not uid and isinstance(info.get("data"), dict):
            uid = info["data"].get("mid") or info["data"].get("uid")
            name = name or info["data"].get("name") or info["data"].get("uname")

    if name:
        print(tr(f"[INFO] User: {name}", f"[INFO] 用户名：{name}"))
    if uid:
        print(tr(f"[INFO] UID: {uid}", f"[INFO] 用户 UID：{uid}"))

    try:
        coins = sync(user.get_self_coins(credential))
        print(tr(f"[INFO] Coins: {coins}", f"[INFO] 硬币余额：{coins}"))
    except Exception:
        print(tr("[WARN] Unable to fetch coin info.", "[WARN] 无法获取硬币余额。"))

    if not uid:
        print(tr("[WARN] Unable to fetch recent videos (missing UID).", "[WARN] 缺少用户 UID，无法获取近期投稿。"))
        return

    try:
        u = user.User(int(uid), credential=credential)
        videos = _extract_videos(sync(u.get_videos(ps=5)))
        if videos:
            print(tr("[INFO] Recent videos:", "[INFO] 近期投稿"))
            for v in videos:
                title = v.get("title") or "Untitled"
                like = None
                if isinstance(v.get("stat"), dict):
                    like = v["stat"].get("like")
                if like is None:
                    like = v.get("like") or v.get("likes")
                suffix = tr(f" (likes: {like})", f"（{like} 个赞）") if like is not None else ""
                print(f"  - {title}{suffix}")
        else:
            print(tr("[INFO] Recent videos: none", "[INFO] 暂无近期投稿。"))
    except Exception:
        print(tr("[WARN] Unable to fetch recent videos.", "[WARN] 无法获取近期投稿。"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="force QR login")
    ap.add_argument("--no-open", action="store_true", help="do not open QR in browser")
    args = ap.parse_args()

    if not args.force:
        credential = load_credential()
        if credential:
            ok, err = refresh_credential(credential)
            if ok:
                save_credential(credential)
                cookie_str = cookie_str_from_credential(credential)
                write_cookie_file(cookie_str)
                print(tr(f"[OK] Refreshed login. Updated {BILI_LOGIN_INFO}.",
                         f"[OK] 已刷新登录状态并更新 {BILI_LOGIN_INFO}。"))
                _print_profile(credential)
                return 0
            print(tr(f"[WARN] Refresh failed ({err}), switching to QR login.",
                     f"[WARN] 刷新登录状态失败（{err}），改用扫码登录。"))

    try:
        credential = _qr_login(args.no_open)
    except Exception as exc:
        print(tr(f"[ERROR] QR login failed: {exc}", f"[ERROR] 扫码登录失败：{exc}"))
        return 1

    save_credential(credential)
    cookie_str = cookie_str_from_credential(credential)
    write_cookie_file(cookie_str)
    print(tr(f"[OK] Login success. Updated {BILI_LOGIN_INFO} and cookie.txt.",
             f"[OK] B 站登录成功，已更新 {BILI_LOGIN_INFO} 和 cookie.txt。"))
    _print_profile(credential)
    return 0


if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    raise SystemExit(main())
