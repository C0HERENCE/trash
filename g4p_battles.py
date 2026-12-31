import base64
import html
import io
import json
import random
import re
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from pyqrcode import QRCode

from console_output import supports_qr_blocks
from g4p_accounts import make_account_path
from game_for_peace.account import get_account_manager
from game_for_peace.gp_client import GpRequestClient, QQCallbackError
from ui_language import tr

QQ_ACCOUNT_NAME = "qq"

USE_UNICODE_BLOCK = supports_qr_blocks()
BLOCK = "\u2588\u2588" if USE_UNICODE_BLOCK else "MM"

def _compact_qr(qr_text):
    lines = [line for line in qr_text.splitlines() if line]
    if not lines:
        return ""
    width = max(len(line) for line in lines)
    lines = [line.ljust(width, "0") for line in lines]
    compact_lines = []
    for i in range(0, len(lines), 2):
        upper = lines[i]
        lower = lines[i + 1] if i + 1 < len(lines) else "0" * width
        row = []
        for u, l in zip(upper, lower):
            if u == "1" and l == "1":
                row.append("\u2588")  # full block
            elif u == "1" and l == "0":
                row.append("\u2580")  # upper half block
            elif u == "0" and l == "1":
                row.append("\u2584")  # lower half block
            else:
                row.append(" ")
        compact_lines.append("".join(row))
    return "\n".join(compact_lines)


def print_cmd_qr(qrText, white=BLOCK, black='  ', enableCmdQR=True):
    if USE_UNICODE_BLOCK:
        sys.stdout.write(' ' * 50 + '\r')
        sys.stdout.flush()
        sys.stdout.write(_compact_qr(qrText) + "\n")
        sys.stdout.flush()
        return

    blockCount = int(enableCmdQR)
    if abs(blockCount) == 0:
        blockCount = 1
    white *= abs(blockCount)
    if blockCount < 0:
        white, black = black, white
    sys.stdout.write(' ' * 50 + '\r')
    sys.stdout.flush()
    qr = qrText.replace('0', white).replace('1', black)
    sys.stdout.write(qr)
    sys.stdout.flush()


def save_qr_image(qr_data, path):
    code = qr_data["qrcode"]["qrcodebase64"]
    raw = base64.b64decode(code)
    Path(path).write_bytes(raw)
    return Path(path)


class QQSignInError(RuntimeError):
    """Safe to display. Never include callback URLs or server response bodies."""


class LoginCancelled(RuntimeError):
    pass


class LoginExpired(RuntimeError):
    pass


def _check_cancel(cancel, delay=0):
    if cancel is not None:
        if cancel.wait(delay):
            raise LoginCancelled("Sign-in cancelled.")
    elif delay:
        time.sleep(delay)


def wait_for_open_id(client, uuid, timeout=120, *, cancel=None):
    last_status = None
    end_time = time.monotonic() + timeout
    while time.monotonic() < end_time:
        _check_cancel(cancel)
        scan = client.request_qr_code_scan_status(uuid, last_status)
        _check_cancel(cancel)
        if scan:
            last_status = scan.get("wx_errcode", last_status)
            code = scan.get("wx_code")
            if code:
                return code
        _check_cancel(cancel, 1)
    raise LoginExpired("qr scan timed out")


def login_flow(client:GpRequestClient, account, *, on_qr=None, cancel=None, on_status=None):
    _check_cancel(cancel)
    if account.login_type == "qq":
        return qq_qr_login_flow(client, account, on_qr=on_qr, cancel=cancel, on_status=on_status)
    if on_qr is None:
        print(tr("requesting wx sdk ticket...", "正在获取微信登录票据…"))
    ticket = client.request_wx_sdk_ticket()
    _check_cancel(cancel)
    if on_qr is None:
        print(tr("requesting qr code...", "正在获取登录二维码，请用微信扫码…"))
    qr_result = client.request_wx_login_qr_code(ticket)
    _check_cancel(cancel)
    if on_qr is None:
        qr_content = f"https://open.weixin.qq.com/connect/confirm?uuid={qr_result['uuid']}"
        print_cmd_qr(QRCode(qr_content).text(1))
    else:
        on_qr(base64.b64decode(qr_result["qrcode"]["qrcodebase64"]))
        _check_cancel(cancel)
    if on_status:
        on_status("waiting")
    open_id = wait_for_open_id(client, qr_result["uuid"], cancel=cancel)
    if on_qr is None:
        print(tr("wechat scan confirmed. requesting auth...", "微信扫码已确认，正在请求授权…"))
    if on_status:
        on_status("confirming")
    _check_cancel(cancel)
    client.get_personal_auth(open_id)
    _check_cancel(cancel)
    info = client.login(open_id)
    _check_cancel(cancel)
    info["_wx_code"] = open_id
    account.save_login_info(info)
    if on_qr is None:
        print(tr("login success. info cached.", "营地登录成功，已保存登录信息。"))
    return info


def qq_login_complete(client:GpRequestClient, account, params, *, cancel=None):
    """用户扫码确认后完成营地登录。"""
    _check_cancel(cancel)
    access_token = params.get("access_token", "")
    try:
        openid = params.get("openid") or client.fetch_qq_openid(access_token)
    except RuntimeError:
        raise QQSignInError(tr("QQ did not return a user ID.", "QQ 授权成功，但未获取到用户标识。")) from None
    _check_cancel(cancel)
    client.get_personal_auth_qq(openid, access_token)
    _check_cancel(cancel)
    try:
        info = client.qq_login(openid, access_token, pay_token=params.get("pay_token", ""), extra=params)
    except (ValueError, RuntimeError):
        raise QQSignInError(tr("Camp rejected QQ sign-in. Check your account in the Camp app.",
                               "QQ 授权成功，但营地登录失败。请在和平营地 App 检查账号状态。")) from None
    _check_cancel(cancel)
    info["loginType"] = "qqconnect"  # 营地端的 QQ loginType 原值；AccountManager 读取时映射为 qq
    account.save_login_info(info)
    return info


def _hash33(text):
    """ptlogin2 的 ptqrtoken 算法：对 cookie qrsig 做 hash33。"""
    value = 0
    for ch in text:
        value += (value << 5) + ord(ch)
    return 2147483647 & value


def _qr_matrix_from_png(png_bytes):
    """把 ptqrshow 返回的二维码 PNG 还原成 pyqrcode.text(1) 风格的 '0'/'1' 文本（1 = 黑模块）。"""
    from PIL import Image

    image = Image.open(io.BytesIO(png_bytes)).convert("L")
    width, height = image.size
    pixels = image.load()

    xs, ys = [], []
    for y in range(height):
        for x in range(width):
            if pixels[x, y] < 128:
                xs.append(x)
                ys.append(y)
    if not xs:
        raise RuntimeError("二维码图片解析失败：没有找到黑色模块")
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)

    # 左上角定位图案的顶边固定为 7 个模块宽，用它推算单个模块的像素数
    run = 0
    for x in range(left, right + 1):
        if pixels[x, top] < 128:
            run += 1
        else:
            break
    if run < 7:
        raise RuntimeError("二维码图片解析失败：定位图案异常")
    module = max(1, round(run / 7))
    count = round((right - left + 1) / module)
    if (count - 21) % 4 != 0:
        raise RuntimeError(f"二维码图片解析失败：模块数 {count} 不是合法 QR 尺寸")

    lines = []
    for row in range(count):
        cy = top + int((row + 0.5) * module)
        chars = []
        for col in range(count):
            cx = left + int((col + 0.5) * module)
            chars.append("1" if pixels[cx, cy] < 128 else "0")
        lines.append("".join(chars))
    return lines


def _pad_qr_lines(lines, quiet=2):
    width = len(lines[0])
    blank = "0" * (width + quiet * 2)
    return [blank] * quiet + ["0" * quiet + line + "0" * quiet for line in lines] + [blank] * quiet


def qq_qr_login_flow(client:GpRequestClient, account, timeout=180, *, on_qr=None, cancel=None, on_status=None):
    """终端里直接打印 QQ 扫码登录二维码（走 QQ 互联移动端授权页背后的 ptlogin2 扫码接口），
    手机 QQ 扫码确认后自动完成营地登录。不需要浏览器，也不需要粘贴链接。
    桌面端提供 on_qr 时只在内存中传递二维码。
    """
    with requests.Session() as session:
        return _qq_scan(client, account, session, timeout, on_qr, cancel, on_status)


def _qq_callback_url(session, url, cancel):
    """Follow only QQ login redirects. Leave the final app URI to the OAuth parser."""
    allowed = {"ptlogin2.qq.com", "xui.ptlogin2.qq.com", "ssl.ptlogin2.qq.com",
               "graph.qq.com", "graph.z.qq.com", "connect.qq.com", "ptlogin2.graph.qq.com",
               "ssl.ptlogin2.graph.qq.com", "imgcache.qq.com"}
    for _ in range(5):
        _check_cancel(cancel)
        uri = urlparse(url)
        if uri.scheme != "https":
            return url
        host = uri.hostname or ""
        if uri.netloc.lower() not in (host, host + ":443") or host not in allowed:
            site = host if re.fullmatch(r"[a-z0-9.-]{1,70}\.qq\.com", host) else "unknown"
            raise QQSignInError(tr(f"Unexpected QQ sign-in site ({site}).", f"未识别的 QQ 登录站点（{site}），已停止跳转。"))
        if host == "imgcache.qq.com":
            # QQ mobile proxy.htm resolves its one-time redirect key via JSONP.
            # Parse only the data. Never execute a server-supplied script.
            if uri.path != "/open/connect/widget/mobile/login/proxy.htm":
                raise QQSignInError(tr("Unexpected QQ relay page.", "QQ 中转页地址不匹配。"))
            fields = parse_qs("&".join((uri.query, uri.fragment.lstrip("?"))))
            keys = fields.get("redirect_uri_key", [])
            if len(keys) != 1:
                raise QQSignInError(tr("Invalid QQ relay parameters.", "QQ 中转参数缺失或重复。"))
            reply = session.get("https://openmobile.qq.com/oauth2.0/m_get_redirect_url",
                                params={"keystr": keys[0]}, headers={"Referer": "https://imgcache.qq.com/"},
                                allow_redirects=False, timeout=15)
            _check_cancel(cancel)
            raw = reply.text.strip().lstrip("\ufeff")
            wrapper = re.fullmatch(r"_Callback\s*\((.*)\)\s*;?", raw, re.S)
            try:
                data = json.loads(wrapper[1] if wrapper else raw)
            except ValueError:
                data = None
            if not isinstance(data, dict) or str(data.get("ret")) != "0" or not isinstance(data.get("url"), str):
                raise QQSignInError(tr("QQ could not resolve this authorization. Request a fresh code.",
                                       "QQ 未能返回本次授权结果，请重新获取二维码。"))
            return data["url"]
        response = session.get(url, allow_redirects=False, timeout=15)
        _check_cancel(cancel)
        if not response.is_redirect:
            match = re.search(r"""(?:location(?:\.href)?\s*=|location\.replace\()\s*["'](auth://www\.qq\.com[^"'\s<>]*)["']""",
                              response.text)
            if match:
                return match[1]
            page = uri.path.rsplit("/", 1)[-1]
            if not re.fullmatch(r"[a-zA-Z_-]{1,28}\.html?", page):
                page = "web"
            raise QQSignInError(tr(f"QQ did not redirect back to the app ({page}).",
                                   f"QQ 页面未跳回应用（{page}），请检查手机上的授权提示。"))
        url = urljoin(url, response.headers["Location"])
        if urlparse(url).scheme == "auth":
            return url
    raise QQSignInError(tr("Too many QQ sign-in redirects.", "QQ 登录跳转次数过多，请重试。"))


def _qq_scan(client, account, session, timeout, on_qr, cancel, on_status):
    _check_cancel(cancel)
    state = secrets.token_hex(8)
    session.headers.update({
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"),
        "Accept-Language": "zh-CN,zh;q=0.9",
    })

    if on_qr is None:
        print(tr("requesting qq login page...", "正在获取 QQ 登录页面…"))
    auth_url = client.build_qq_auth_url(state)
    first = session.get(auth_url, timeout=15)
    _check_cancel(cancel)
    # 移动端授权页是一个中转壳，真正的登录页地址在脚本的 location.replace 里
    match = re.search(r"(https://xui\.ptlogin2\.qq\.com/cgi-bin/xlogin\?[^\"'<>\\\s]+)", first.text)
    xlogin_url = html.unescape(match.group(1)) if match else first.url
    if "ptlogin2.qq.com" not in xlogin_url:
        raise RuntimeError("没有拿到 QQ 登录页地址，请稍后重试")
    session.get(xlogin_url, headers={"Referer": auth_url}, timeout=15)
    _check_cancel(cancel)

    query = parse_qs(urlparse(xlogin_url).query)
    appid = query["appid"][0]
    s_url = query["s_url"][0]
    daid = query.get("daid", [""])[0]
    pt_3rd_aid = query.get("pt_3rd_aid", [""])[0]

    if on_qr is None:
        print(tr("requesting qq qr code...", "正在获取 QQ 登录二维码…"))
    show = session.get(
        "https://xui.ptlogin2.qq.com/ssl/ptqrshow",
        params={"s": 8, "e": 0, "appid": appid, "type": 0, "t": random.random(),
                "u1": s_url, "daid": daid, "pt_3rd_aid": pt_3rd_aid},
        headers={"Referer": xlogin_url},
        timeout=15,
    )
    _check_cancel(cancel)
    qrsig = session.cookies.get("qrsig")
    if not qrsig or not show.content:
        raise RuntimeError("获取 QQ 登录二维码失败，请稍后重试")

    if on_qr is None:
        lines = _pad_qr_lines(_qr_matrix_from_png(show.content))
        print(tr(f"Scan this code with QQ on your phone to sign in. It expires in {timeout // 60} minutes.",
                 f"请用手机 QQ 扫码登录，二维码在 {timeout // 60} 分钟内有效。"))
        print_cmd_qr("\n".join(lines))
        qr_path = Path(make_account_path(QQ_ACCOUNT_NAME).parent) / "qq_login_qr.png"
        qr_path.write_bytes(show.content)
        print(tr(f"If the terminal code is hard to read, open this image: {qr_path}",
                 f"如果终端中的二维码不清晰，请打开图片 {qr_path}"))
    else:
        on_qr(show.content)
        _check_cancel(cancel)

    raw_query = urlparse(xlogin_url).query
    h5sig = query.get("h5sig", [""])[0]
    # pt_openlogin_data 传原始串，由 requests 做一次编码；预先 quote 会变成双重编码，服务端报 code 7 参数错误
    openlogin_data = f"{raw_query}&pt_flex=1&loginfrom=&h5sig={h5sig}&loginty=3&"
    aegis_uid = "-".join(filter(None, [
        session.cookies.get("pt_serverip", ""),
        session.cookies.get("pt_clientip", ""),
        f"{random.randint(0, 9999):04d}",
    ]))
    poll_params = {
        "u1": s_url, "from_ui": 1, "type": 1, "ptlang": 2052,
        "ptqrtoken": _hash33(qrsig), "daid": daid, "aid": appid, "pt_3rd_aid": pt_3rd_aid,
        "pt_openlogin_data": openlogin_data, "device": 2, "ptopt": 1, "pt_uistyle": 35,
        "jsver": "526f1ebd", "aegis_uid": aegis_uid,
    }
    if on_qr is None:
        print(tr("waiting for scan...", "等待扫码…"))
    if on_status:
        on_status("waiting")
    end_time = time.monotonic() + timeout
    scanned = False
    while time.monotonic() < end_time:
        _check_cancel(cancel)
        poll_params["r"] = random.random()
        poll = session.get("https://xui.ptlogin2.qq.com/ssl/ptqrlogin", params=poll_params,
                           headers={"Referer": xlogin_url}, timeout=15)
        _check_cancel(cancel)
        parts = re.findall(r"'((?:\\.|[^'\\])*)'", poll.text)
        code = parts[0] if parts else ""
        if code == "0":
            redirect_url = parts[2] if len(parts) > 2 else ""
            nickname = parts[5] if len(parts) > 5 else ""
            break
        if code == "65":
            raise LoginExpired("QQ 二维码已失效，请重新运行")
        if code == "67" and not scanned:
            scanned = True
            if on_qr is None:
                print(tr("scan detected. please confirm on your phone...", "已扫码，请在手机上确认登录…"))
            if on_status:
                on_status("scanned")
        _check_cancel(cancel, 2)
    else:
        raise LoginExpired("qq qr scan timed out")

    if on_qr is None:
        print(tr("qq scan confirmed. requesting auth...", "QQ 扫码已确认，正在请求授权…"))
    if on_status:
        on_status("confirming")
    _check_cancel(cancel)
    redirect_url = _qq_callback_url(session, redirect_url, cancel)
    try:
        params = client.parse_qq_redirect(redirect_url)
    except QQCallbackError as exc:
        reason = {
            "https": tr("QQ returned a web page instead of app authorization.", "QQ 返回了网页跳转地址，未完成应用授权。"),
            "address": tr("Unexpected QQ callback address.", "QQ 授权回调地址不匹配。"),
            "denied": tr("QQ did not grant authorization.", "QQ 未同意应用授权。"),
            "missing": tr("QQ did not return authorization data.", "QQ 回调中缺少授权信息。"),
            "duplicate": tr("Ambiguous QQ authorization data.", "QQ 返回了重复的授权参数。"),
        }
        raise QQSignInError(reason[str(exc)]) from None
    except ValueError:
        raise QQSignInError(tr("Invalid QQ authorization callback. Request another code.",
                               "QQ 授权回调格式无效，请重新获取二维码。")) from None
    if params.get("state") != state:
        raise QQSignInError(tr("QQ authorization did not match this code.",
                               "QQ 授权结果与本次二维码不匹配，请关闭其他登录窗口后重试。"))
    info = qq_login_complete(client, account, params, cancel=cancel)
    if on_qr is None:
        print(tr("login success. info cached.", "营地登录成功，已保存登录信息。") + (' (' + nickname + ')' if nickname else ''))
    return info


def g4p_login(account_path=None, login_type=None, interactive=True):
    account = get_account_manager(path=account_path, login_type=login_type)
    if not interactive and not account.is_valid_login():
        raise RuntimeError(tr("Camp sign-in is missing or expired. Sign in again through the account manager.",
                              "营地登录信息缺失或已过期，请在账号管理中重新扫码。"))
    client = GpRequestClient(account)
    if not account.is_valid_login():
        login_flow(client, account)
    roles = client.get_all_roles()
    if not roles:
        raise RuntimeError("role list empty")
    account.role_list = roles
    account.game_open_id = roles[0]['openid']
    return client

def is_g4p_logged_in(account_path=None) -> bool:
    """Return True if cached login data is still valid."""
    account = get_account_manager(path=account_path)
    return bool(account.is_valid_login())



if __name__ == "__main__":
    from console_output import configure_output
    configure_output()
    if len(sys.argv) > 1 and sys.argv[1] == "qq":
        g4p_login(account_path=make_account_path(QQ_ACCOUNT_NAME), login_type="qq")
    else:
        g4p_login()
    print(tr(" logged in", " 已登录"))
