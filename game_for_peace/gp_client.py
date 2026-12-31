import hashlib
import re
import time
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import requests

from game_for_peace.account import get_account_manager
from game_for_peace.device_info import DeviceInfoManager

# 和平营地（Android 包名 com.tencent.gamehelper.pg）在 QQ 互联登记的 APP_ID。
QQ_APP_ID = "1105412664"
QQ_AUTH_URL = "https://graph.qq.com/oauth2.0/authorize"
QQ_REDIRECT_URI = "auth://www.qq.com"
QQ_ME_URL = "https://graph.qq.com/oauth2.0/me"


class QQCallbackError(ValueError):
    """Only a fixed reason code, never the authorization URL."""


class GpRequestClient:
    def __init__(self, account_manager, session=None):
        self.account_manager = account_manager
        self.device_manager = DeviceInfoManager()
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "FkG4P-Python"})
        self.base_url = "https://formal.api.gp.qq.com"

    def _post(self, path=None, data=None, json_data=None, full_url=None):
        if not full_url:
            url = f"{self.base_url}/{path.lstrip('/')}"
        else:
            url = full_url
        resp = self.session.post(url, data=data, json=json_data, timeout=30)
        resp.raise_for_status()
        return resp

    def request_wx_sdk_ticket(self):
        resp = self._post("user/getwxsdkticket")
        payload = resp.json()
        ticket = payload.get("data")
        if not ticket:
            raise RuntimeError("no sdk ticket returned")
        return ticket

    def request_wx_login_qr_code(self, sdk_ticket):
        now_ms = str(int(time.time() * 1000))
        app_id = "wxb7659468ecf2f4ce"
        to_sign = f"appid={app_id}&noncestr={now_ms}&sdk_ticket={sdk_ticket}&timestamp={now_ms}"
        signature = hashlib.sha1(to_sign.encode()).hexdigest()
        resp = self.session.get(
            "https://open.weixin.qq.com/connect/sdk/qrconnect",
            params={
                "appid": app_id,
                "noncestr": now_ms,
                "timestamp": now_ms,
                "scope": "snsapi_userinfo",
                "signature": signature,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if "qrcode" not in data:
            raise RuntimeError("qr code response invalid")
        return data

    def request_qr_code_scan_status(self, uuid, last_status=None):
        try:
            params = {"uuid": uuid, "f": "json"}
            if last_status is not None:
                params["last"] = last_status
            resp = self.session.get(
                "https://long.open.weixin.qq.com/connect/l/qrconnect",
                params=params,
                headers={
                    "User-Agent": "Apache-HttpClient/UNAVAILABLE (java 1.4)",
                    "Connection": "Keep-Alive",
                },
                timeout=10,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            return None

    def get_personal_auth(self, open_id):
        resp = self._post(
            "user/getpersonalauth",
            json_data={
                "accessToken": "",
                "loginType": "wx",
                "openid": open_id,
            },
        )
        return resp.text

    def login(self, open_id):
        form = self.device_manager.get_common_info()
        form.update(
            {
                "code": open_id,
                "loginType": "wx",
                "autoLogin": "0",
                "gameOpenId": self.account_manager.game_open_id,
                "uin": "",
                "accessToken": "",
                "lastGetRemarkTime": "0",
                "lastLoginTime": "0",
                "appOpenid": "",
                "payToken": "",
            }
        )
        resp = self._post("user/login", data=form)
        result = resp.json()
        data = result.get("data")
        if not data:
            raise RuntimeError("login failed")
        return data

    # ------------------------------------------------------------------ QQ 登录
    @staticmethod
    def build_qq_auth_url(state, app_id=QQ_APP_ID):
        """营地 Android 端走 QQ 互联 implicit 流程（response_type=token），回调 auth://www.qq.com。"""
        if not app_id:
            raise RuntimeError("未配置营地 QQ APP_ID（请填写 gp_client.QQ_APP_ID）")
        params = {
            "response_type": "token",
            "client_id": app_id,
            "redirect_uri": QQ_REDIRECT_URI,
            "state": state,
            "scope": "get_user_info",
            # display=mobile 必须保留：营地 APP_ID 是移动应用，QQ 互联只在 mobile 模式下接受
            # auth://www.qq.com 这个回调；去掉会被当作网站应用校验回调域，报 100010
            # "redirect uri is illegal"。mobile 页在 PC 上是账号密码登录框，授权后回跳链接相同。
            "display": "mobile",
        }
        return f"{QQ_AUTH_URL}?{urlencode(params)}"

    @staticmethod
    def parse_qq_redirect(text):
        """仅处理本次扫码授权返回的回调。"""
        # ptuiCB returns a JavaScript string. Decode escapes without executing it.
        text = re.sub(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(/))",
                      lambda m: m[3] or chr(int(m[1] or m[2], 16)), text.strip())
        if text.lower().startswith("auth%3a"):
            text = unquote(text)
        uri = urlparse(text.replace("&amp;", "&"))
        if uri.scheme != "auth" or uri.netloc.lower() != "www.qq.com" or uri.path not in ("", "/") or uri.params:
            raise QQCallbackError("https" if uri.scheme == "https" else "address")
        fields = parse_qs("&".join((uri.query, uri.fragment.lstrip("?"))), keep_blank_values=True)
        if not fields.get("access_token", [""])[0]:
            raise QQCallbackError("denied" if "error" in fields else "missing")
        if any(len(v) != 1 for k, v in fields.items()
               if k in ("access_token", "openid", "state", "pay_token", "pf", "pfkey")):
            raise QQCallbackError("duplicate")
        return {k: v[0] for k, v in fields.items()}

    def fetch_qq_openid(self, access_token):
        resp = self.session.get(QQ_ME_URL, params={"access_token": access_token}, timeout=10)
        if not resp.ok:
            raise RuntimeError("获取 QQ 用户标识失败")
        match = re.search(r'"openid"\s*:\s*"([^"]+)"', resp.text)
        if not match:
            raise RuntimeError("获取 QQ 用户标识失败")
        return match.group(1)

    def get_personal_auth_qq(self, openid, access_token):
        """读取营地个人授权状态，网络异常时给出提示。"""
        try:
            resp = self._post("user/getpersonalauth", json_data={"accessToken": access_token, "loginType": "qqconnect", "openid": openid})
            return resp.text
        except requests.RequestException:
            print("[WARN] QQ 授权信息查询失败。")
            return None

    def qq_login(self, openid, access_token, pay_token="", extra=None):
        # 参数集与营地 Android 3.39.2 的 UserLoginScene.initQQParams 一致（jadx 反编译核对）：
        # appId / loginType="qqconnect" / autoLogin / appOpenid / accessToken / payToken / lastLoginTime / lastGetRemarkTime。
        form = self.device_manager.get_common_info()
        form.update(
            {
                "appId": QQ_APP_ID,
                "loginType": "qqconnect",
                "autoLogin": "0",
                "appOpenid": openid,
                "accessToken": access_token,
                "payToken": pay_token or "",
                "lastLoginTime": "0",
                "lastGetRemarkTime": "0",
            }
        )
        for key in ("pf", "pfkey"):
            if extra and extra.get(key):
                form[key] = extra[key]
        resp = self._post("user/login", data=form)
        result = resp.json()
        data = result.get("data")
        if not data:
            raise RuntimeError("QQ 登录失败，请重新扫码。")
        return data

    def _open_id(self):
        """营地登录态里的 openId：微信登录返回 appOpenid；QQ(qqconnect) 登录没有该字段，openid 存在 uin 里。"""
        info = self.account_manager.login_info or {}
        return info.get("appOpenid") or info.get("uin") or ""

    def get_all_roles(self):
        info = self.account_manager.login_info
        form = self.device_manager.get_common_info()
        form.update(
            {
                "openId": self._open_id(),
                "gameOpenId": self.account_manager.game_open_id,
                "gameId": self.account_manager.game_id,
                "userId": info["userId"],
                "token": info["token"],
                "friendUserId": info["userId"],
            }
        )
        resp = self._post("game/allrolelistv2", data=form)
        payload = resp.json()
        data = payload.get("data") or {}
        roles = data.get("20004") or data.get("roles")
        if roles is None:
            raise RuntimeError("role list missing")
        return roles

    def get_recent_battle_list(self, role_id=None, count=10):
        info = self.account_manager.login_info
        form = self.device_manager.get_common_info()
        form.update(
            {
                "openId": self._open_id(),
                "gameOpenId": self.account_manager.game_open_id,
                "gameId": self.account_manager.game_id,
                "roleId": role_id or self._default_role_id(),
                "userId": info["userId"],
                "token": info["token"],
                "pageSize": count
            }
        )
        resp = self._post("play/getrecentbattlelist", data=form)
        payload = resp.json()
        data = payload.get("data")
        if not data:
            raise RuntimeError("error request")
        return data
    
    def get_battle_mode_tabs(self):
        info = self.account_manager.login_info
        form = self.device_manager.get_common_info()
        form.update(
            {
                "openId": self._open_id(),
                "gameOpenId": self.account_manager.game_open_id,
                "gameId": self.account_manager.game_id,
                "userId": info["userId"],
                "friendUserId": info["userId"],
                "token": info["token"]
            }
        )
        resp = self._post("play/getbattlefilters", data=form)
        payload = resp.json()
        data = payload.get("data")
        if not data:
            raise RuntimeError("error request")
        return data

    def get_pubg_battle_list(self, role_id=None, page=1, count=20, tabIndex=1, modes="101"):
        info = self.account_manager.login_info
        form = self.device_manager.get_common_info()
        form.update(
            {
                "openId": self._open_id(),
                "page": page,
                "pageSize": count,
                "gameOpenId": self.account_manager.game_open_id,
                "gameId": self.account_manager.game_id,
                "roleId": role_id or self._default_role_id(),
                "userId": info["userId"],
                "token": info["token"],
                "filter": "0",
                "tabIndex": tabIndex,
                "mode": modes
            }
        )
        resp = self._post("play/getpubgbattlelist", data=form)
        payload = resp.json()
        data = payload.get("data")
        if not data:
            raise RuntimeError("error request")
        return data
    
    def parse_replay_data(self, role_id=None, battleId=None):
        info = self.account_manager.login_info
        form = self.device_manager.get_common_info()
        form.update(
            {
                "openId": self._open_id(),
                "gameOpenId": self.account_manager.game_open_id,
                "gameId": self.account_manager.game_id,
                "roleId": role_id or self._default_role_id(),
                "userId": info["userId"],
                "token": info["token"],
                "battleId": battleId
            }
        )
        resp = self._post("play/parsereplaydata", data=form)
        payload = resp.json()
        data = payload.get("data")
        if not data:
            raise RuntimeError("error request")
        return data
    
    def get_pubg_replay_data(self, battleId=None):
        info = self.account_manager.login_info
        form = self.device_manager.get_common_info()
        form.update(
            {
                "bopenid": self.account_manager.game_open_id,
                "battleId": battleId,
                "env": "",
                "serverIndex": "5",
                "openId": self._open_id(),
                "gameId": self.account_manager.game_id
            }
        )
        resp = self._post(full_url="https://c.gp.qq.com/h5/getpubgreplaydata4.php", data=form)
        payload = resp.json()
        data = payload.get("data")
        if not data:
            raise RuntimeError("error request")
        return data

    def _default_role_id(self):
        roles = self.account_manager.role_list or []
        for role in roles:
            if role.get("isMainRole"):
                return role.get("roleId")
        return roles[0]["roleId"] if roles else ""


def get_gp_client():
    return GpRequestClient(get_account_manager())
