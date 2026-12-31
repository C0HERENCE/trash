"""桌面营地账号。枚举和选择仅访问本地，扫码和校验在后台线程执行。"""
from __future__ import annotations

import json
import os
from contextlib import closing, contextmanager
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

import requests

from g4p_accounts import ACCOUNTS_DIR, list_account_paths
from g4p_battles import LoginCancelled, LoginExpired, QQSignInError, _check_cancel, login_flow, qq_qr_login_flow
from game_for_peace.account import LOGIN_INFO_PATH, AccountManager
from game_for_peace.gp_client import GpRequestClient
from ui_language import tr

SELECTION_PATH = Path("desktop_accounts.json")


class AccountError(ValueError):
    """可显示在窗口中的错误，不透传服务响应或登录链接。"""


class _PendingAccount(AccountManager):
    # 原命令行登录流程在获取角色前就写文件，桌面端先把登录结果留在内存中。
    def save_login_info(self, info):
        self.login_info = info


def _paths():
    paths = list_account_paths()
    if LOGIN_INFO_PATH.is_file():
        paths.append(LOGIN_INFO_PATH)
    return [path for path in paths if not path.is_symlink()]


def _resolve(key):
    for path in _paths():
        if path.as_posix() == key:
            return path
    raise AccountError(tr("Account file not found. Refresh the list.", "账号文件不存在，请刷新账号列表。"))


def _selection():
    try:
        keys = json.loads(SELECTION_PATH.read_text(encoding="utf-8-sig"))["selected"]
        return set(keys) if isinstance(keys, list) and all(isinstance(k, str) for k in keys) else set()
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        # 偏好损坏时要求重新选择，避免换成其他账号。
        return set()


def _summary(path):
    try:
        account = AccountManager(path=path)
        valid = account.is_valid_login()
        login_type = account.login_type
        info = account.login_info or {}
    except AttributeError:  # 旧版 AccountManager 会对非对象 JSON 调用 .get()
        info, login_type, valid = {}, "wx", False
    roles = info.get("_desktop_roles", [])
    return dict(key=path.as_posix(), name=path.stem, login_type=login_type, valid=valid,
                nickname=info.get("userName") if isinstance(info.get("userName"), str) else "",
                roles=[s for s in roles if isinstance(s, str)] if isinstance(roles, list) else [])


def list_accounts() -> list[dict]:
    """返回允许展示的字段。valid 仅表示本地字段完整，在线状态由 check_account 核实。"""
    rows = [_summary(path) for path in _paths()]
    selected = _selection()
    if selected is None:
        legacy = LOGIN_INFO_PATH.as_posix()
        selected = {r["key"] for r in rows if r["valid"] and r["key"] != legacy} or {legacy}
    for row in rows:
        row["selected"] = row["valid"] and row["key"] in selected
    return rows


def selected_paths() -> list[Path]:
    return [Path(row["key"]) for row in list_accounts() if row["selected"]]


def _write(path, data, *, create=False, cancel=None):
    """在同卷写完再提交。新增文件不可覆盖其他窗口刚完成的扫码。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as temp:
            pending = Path(temp) / "pending.json.tmp"
            pending.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            _check_cancel(cancel)
            if not create:
                pending.replace(path)
            elif os.name == "nt":
                pending.rename(path)  # Windows 的 rename 在目标存在时失败。
            else:
                os.link(pending, path)
    except FileExistsError:
        raise AccountError(tr("This label is taken. Choose another or sign in again.",
                              "已有同名账号，请换一个备注或选择重新扫码。")) from None
    except OSError:
        raise AccountError(tr("Could not save. Check project permissions and available disk space.",
                              "无法保存，请检查项目目录的写入权限和可用空间。")) from None


def save_selection(keys: list[str]) -> None:
    valid = {row["key"] for row in list_accounts() if row["valid"]}
    if not isinstance(keys, list) or not all(isinstance(k, str) and k in valid for k in keys):
        raise AccountError(tr("Refresh the list or sign in again.", "所选账号无效，请刷新列表或重新扫码。"))
    _write(SELECTION_PATH, {"selected": list(dict.fromkeys(keys))})


def delete_account(key: str) -> None:
    path = _resolve(key)
    if path.parent == ACCOUNTS_DIR and (ACCOUNTS_DIR.is_symlink() or
                                       getattr(ACCOUNTS_DIR, "is_junction", lambda: False)()):
        raise AccountError(tr("Check the account directory.", "请检查账号目录，无法删除链接目录中的文件。"))
    remaining = [p.as_posix() for p in selected_paths() if p != path]
    try:
        path.unlink()
    except OSError:
        raise AccountError(tr("Could not delete the sign-in file.", "无法删除本地登录文件，请检查文件权限。")) from None
    try:
        save_selection(remaining)
    except AccountError:
        raise AccountError(tr("File deleted. Check your account selection.", "账号已删除，但选择未保存，请检查勾选状态。")) from None


@contextmanager
def _client(account):
    try:
        client = GpRequestClient(account)
        with closing(client.session):
            yield client
    except (LoginCancelled, AccountError):
        raise
    except QQSignInError as exc:
        raise AccountError(str(exc)) from None
    except LoginExpired:
        raise AccountError(tr("QR code expired. Request another code.", "二维码已过期，请重新获取。")) from None
    except requests.RequestException:
        raise AccountError(tr("Sign-in service unreachable. Check your connection and try again.",
                              "暂时无法连接登录服务，请检查网络后重试。")) from None
    except Exception:
        raise AccountError(tr("Camp could not verify your account or roles. Sign in again.",
                              "营地登录或角色校验失败，请重新扫码。")) from None


def _verified_roles(client):
    try:
        roles = client.get_all_roles()
    except (RuntimeError, ValueError):
        raise AccountError(tr("Camp could not load roles. Check your linked characters in the Camp app.",
                              "营地角色查询失败，请在和平营地 App 检查角色绑定。")) from None
    if not isinstance(roles, list) or not roles or any(
        not isinstance(r, dict) or not r.get("roleId") or not r.get("openid")
        or not isinstance(r.get("roleName"), str) or not r["roleName"].strip()
        for r in roles
    ):
        raise AccountError(tr("Camp found no usable roles. Check which account you scanned with.",
                              "营地未返回可用的游戏角色，请核对扫码账号。"))
    return [r["roleName"] for r in roles]


def check_account(key: str) -> dict:
    """请求营地角色列表，不修改已有登录信息。"""
    path = _resolve(key)
    row = next(r for r in list_accounts() if r["key"] == key)
    if not row["valid"]:
        raise AccountError(tr("Incomplete sign-in. Scan again.", "登录信息不完整，请重新扫码。"))
    with _client(AccountManager(path=path)) as client:
        row["roles"] = _verified_roles(client)
    return row


def _new_path(name):
    name = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(name) <= 32 or not all(c.isalnum() or c in "-_" for c in name):
        raise AccountError(tr("Use 1–32 letters, digits, underscores or hyphens for the label.",
                              "请输入 1 至 32 个字的备注，可用中英文、数字、下划线和短横线。"))
    if PureWindowsPath(name).is_reserved():
        raise AccountError(tr("Windows reserves this name. Choose another label.", "此备注是 Windows 保留文件名，请换一个。"))
    path = ACCOUNTS_DIR / f"{name}.txt"
    if path.exists() or any(p.name.casefold() == path.name.casefold() for p in _paths()):
        raise AccountError(tr("This label is taken. Choose another or sign in again.",
                              "已有同名账号，请换一个备注或选择重新扫码。"))
    return path


def add_account(name, login_type, on_qr, cancel, on_status=None, *, replace_key=None) -> dict:
    """扫码成功且服务返回角色后才写入。重新扫码时核对营地身份，保留原有选择。"""
    _check_cancel(cancel)
    if login_type not in ("wx", "qq") or not callable(on_qr):
        raise AccountError(tr("Select WeChat or QQ.", "请选择微信或 QQ 扫码登录。"))
    create = replace_key is None
    path = _new_path(name) if create else _resolve(replace_key)
    try:
        account = _PendingAccount(path=path, login_type=login_type)
        previous = account.login_info or {}
        if account.login_type != login_type:
            raise AccountError(tr("Use the original sign-in method.", "请使用原账号的登录方式重新扫码。"))
    except AttributeError:
        raise AccountError(tr("The account file is damaged. Add it under a new label.",
                              "已有账号文件损坏，请使用新备注添加。")) from None
    account.login_info = None
    if not create and not previous.get("userId"):
        raise AccountError(tr("Cannot verify the original identity. Add it under a new label.",
                              "无法核对原账号身份，请使用新备注添加。"))
    with _client(account) as client:
        flow = qq_qr_login_flow if login_type == "qq" else login_flow
        info = flow(client, account, on_qr=on_qr, cancel=cancel, on_status=on_status)
        _check_cancel(cancel)
        if not account.is_valid_login():
            raise AccountError(tr("Incomplete Camp sign-in. Scan again.", "营地未返回完整登录信息，请重新扫码。"))
        if previous.get("userId") and str(previous["userId"]) != str(info["userId"]):
            raise AccountError(tr("Different account identity. The previous account is unchanged. Add a separate account.",
                                  "扫码身份与原账号不同，未覆盖原账号。请单独添加。"))
        info["_desktop_roles"] = _verified_roles(client)
    _check_cancel(cancel)
    if not create:
        try:
            same = not path.is_symlink() and AccountManager(path).login_info == previous
        except AttributeError:
            same = False
        if not same:
            raise AccountError(tr("The account changed during sign-in. Refresh and try again.",
                                  "扫码期间账号文件已变化，请刷新列表重试。"))
    _write(path, info, create=create, cancel=cancel)
    return next(r for r in list_accounts() if r["key"] == path.as_posix())
