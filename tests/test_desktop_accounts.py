"""在隔离目录中验证桌面扫码和账号选择。所有网络请求都由测试替身接管。"""
import base64
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import desktop_accounts as accounts
import g4p_battles as login


class DesktopAccountTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        stack.callback(os.chdir, Path.cwd())
        os.chdir(folder)
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        self.request = stack.enter_context(patch.object(requests.Session, "request",
                                                       side_effect=AssertionError("Unexpected network request")))
        self.roles = [dict(roleName="角色甲", roleId=10, openid="a"), dict(roleName="角色乙", roleId=20, openid="b")]
        self.client = Mock()
        self.client.request_wx_login_qr_code.return_value = dict(
            uuid="test", qrcode=dict(qrcodebase64=base64.b64encode(b"wx-image")))
        self.client.request_qr_code_scan_status.return_value = dict(wx_code="test")
        self.client.login.side_effect = lambda code: self.info()
        self.client.qq_login.side_effect = lambda *a, **kw: self.info()
        self.client.get_all_roles.return_value = self.roles
        self.make_client = stack.enter_context(patch.object(accounts, "GpRequestClient", return_value=self.client))
        self.cancel = threading.Event()
        self.qr, self.status = [], []

    @staticmethod
    def info(**kwargs):
        return dict(dict(token="local-test-secret", userId="5", userName="用户", loginType="wx"), **kwargs)

    def save(self, filename, **kwargs):
        path = Path(filename)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(self.info(**kwargs)), encoding="utf-8")
        return path

    def add(self, name="新账号", kind="wx", **kwargs):
        return accounts.add_account(name, kind, self.qr.append, self.cancel, self.status.append, **kwargs)

    def test_delete_only_listed_account_and_keep_selection(self):
        first = self.save("g4p_accounts/a.txt")
        other = self.save("g4p_accounts/b.txt")
        outside = self.save("other.txt")
        with self.assertRaises(accounts.AccountError):
            accounts.delete_account("g4p_accounts/../other.txt")
        accounts.delete_account(first.as_posix())
        self.assertFalse(first.exists())
        self.assertTrue(outside.exists())
        self.assertEqual(accounts.selected_paths(), [other])
        accounts.delete_account(other.as_posix())
        self.assertEqual(accounts.selected_paths(), [])

    def test_offline_selection_and_legacy_fallback(self):
        legacy = self.save("LoginInfo.txt")
        self.assertEqual(accounts.selected_paths(), [legacy])
        first = self.save("g4p_accounts/1.txt", loginType="qqconnect")
        second = self.save("g4p_accounts/2.txt")
        self.assertEqual(accounts.selected_paths(), [first, second])
        self.assertEqual(accounts.list_accounts()[0]["login_type"], "qq")
        accounts.save_selection([second.as_posix()])
        self.assertEqual(accounts.selected_paths(), [second])
        accounts.save_selection([first.as_posix(), legacy.as_posix()])
        self.assertEqual(accounts.selected_paths(), [first, legacy])
        accounts.save_selection([])
        self.assertEqual(accounts.selected_paths(), [])
        self.assertNotIn("local-test-secret", str(accounts.list_accounts()))
        self.assertNotIn("local-test-secret", accounts.SELECTION_PATH.read_text())
        self.make_client.assert_not_called()
        self.request.assert_not_called()

    def test_unknown_key_corrupt_preferences_and_invalid_account_never_switch_user(self):
        self.save("g4p_accounts/1.txt")
        invalid = Path("g4p_accounts/broken.txt")
        invalid.write_text("[1]")
        self.assertFalse(accounts.list_accounts()[1]["valid"])
        for key in ("../other.txt", invalid.as_posix(), "cookie.txt"):
            with self.subTest(key=key), self.assertRaises(accounts.AccountError):
                accounts.save_selection([key])
        for state in ("{", "[]", '{"selected":["missing.txt"]}'):
            accounts.SELECTION_PATH.write_text(state)
            self.assertEqual(accounts.selected_paths(), [])
        self.make_client.assert_not_called()

    def test_noninteractive_does_not_start_a_terminal_login(self):
        for kind in ("wx", "qq"):
            with self.subTest(kind=kind), self.assertRaisesRegex(RuntimeError, "sign-in|登录"):
                login.g4p_login(Path("missing.txt"), login_type=kind, interactive=False)
        self.request.assert_not_called()

    def test_wx_verified_only_then_saved_with_roles_and_no_qr_artifact(self):
        path = Path("g4p_accounts/新账号.txt")
        def verify():
            self.assertFalse(path.exists())
            return self.roles
        self.client.get_all_roles.side_effect = verify
        row = self.add()
        self.assertEqual(self.qr, [b"wx-image"])
        self.assertEqual(self.status, ["waiting", "confirming"])
        self.assertEqual(row["roles"], ["角色甲", "角色乙"])
        self.assertEqual(row, accounts.list_accounts()[0])
        self.assertEqual(path, Path(row["key"]))
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(self.output.getvalue(), "")
        self.client.session.close.assert_called_once()

    def test_qq_web_redirect_stops_at_app_and_rejects_foreign_sites(self):
        session = Mock()
        start = "https://ssl.ptlogin2.qq.com/start"
        end = "auth://www.qq.com/#access_token=test&state=abc"
        session.get.side_effect = [Mock(is_redirect=True, headers={"Location": "/next"}),
                                   Mock(is_redirect=True, headers={"Location": end})]
        self.assertEqual(login._qq_callback_url(session, start, self.cancel), end)
        self.assertEqual(session.get.call_count, 2)
        for call in session.get.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
        session.get.side_effect = [Mock(is_redirect=True, headers={"Location": "https://graph.qq.com.invalid/"})]
        with self.assertRaises(login.QQSignInError):
            login._qq_callback_url(session, start, self.cancel)
        self.assertEqual(session.get.call_count, 3)
        relay = "https://imgcache.qq.com/open/connect/widget/mobile/login/proxy.htm#redirect_uri_key=example"
        session.get.side_effect = [Mock(text='_Callback(' + json.dumps(dict(ret=0, url=end)) + ');')]
        self.assertEqual(login._qq_callback_url(session, relay, self.cancel), end)
        self.assertEqual(session.get.call_args.kwargs["params"], {"keystr": "example"})
        session.get.side_effect = [Mock(text='_Callback({"ret":1003});')]
        with self.assertRaises(login.QQSignInError):
            login._qq_callback_url(session, relay, self.cancel)
        session.get.side_effect = [Mock(is_redirect=False, text=f"location.replace('{end}')")]
        self.assertEqual(login._qq_callback_url(session, start, self.cancel), end)

    def test_qq_callback_encodings_and_validation(self):
        parse = login.GpRequestClient.parse_qq_redirect
        for url in (r"auth:\/\/www.qq.com\/#access_token=test\x26state\u003dabc",
                    "auth%3A%2F%2Fwww.qq.com%23access_token%3Dtest%26state%3Dabc",
                    "auth://www.qq.com?state=abc#access_token=test",
                    "auth://www.qq.com/#?access_token=test&amp;state=abc"):
            with self.subTest(url=url):
                self.assertEqual(parse(url), dict(access_token="test", state="abc"))
        for url in ("auth://www.qq.com.example.org/#access_token=test",
                    "auth://www.qq.com/?state=abc#access_token=test&state=xyz",
                    "auth://www.qq.com/#access_token=test&access_token=",
                    "auth://www.qq.com/#state=abc"):
            with self.assertRaises(ValueError):
                parse(url)

    def test_qq_scan_uses_gui_callback_and_expires_without_overwriting(self):
        self.client.parse_qq_redirect.side_effect = lambda _: dict(
            openid="test", access_token="test", state=self.client.build_qq_auth_url.call_args.args[0])
        start = Mock(text="", url="https://xui.ptlogin2.qq.com/cgi-bin/xlogin?appid=01&s_url=test")
        with patch.object(requests, "Session") as session, patch.object(self.cancel, "wait", return_value=False):
            browser = session.return_value.__enter__.return_value
            browser.cookies = dict(qrsig="test")
            browser.get.side_effect = [start, Mock(), Mock(content=b"qq-image"), Mock(text="'67'"),
                                       Mock(text="'0','','test'")]
            row = self.add("QQ1", "qq")
            self.assertEqual(row["login_type"], "qq")
            self.assertEqual(self.qr, [b"qq-image"])
            self.assertEqual(self.status, ["waiting", "scanned", "confirming"])
            path = Path(row["key"])
            before = path.read_bytes()
            browser.get.side_effect = [start, Mock(), Mock(content=b"qq-image"), Mock(text="'65'")]
            with self.assertRaisesRegex(accounts.AccountError, "过期|expired"):
                self.add("QQ1", "qq", replace_key=row["key"])
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(self.output.getvalue(), "")

    def test_invalid_duplicate_or_reserved_name_does_not_start_login(self):
        path = self.save("g4p_accounts/Old.txt")
        self.save("LoginInfo.txt")
        before = path.read_bytes()
        for name in ("old", "Old", "logininfo", "空 格", "CON", "..", "x/y", "", "a" * 33):
            with self.subTest(name=name), self.assertRaises(accounts.AccountError):
                self.add(name)
        self.assertEqual(path.read_bytes(), before)
        self.make_client.assert_not_called()

    def test_refresh_cannot_change_method_or_overwrite_unknown_identity(self):
        wx = self.save("LoginInfo.txt")
        qq = self.save("g4p_accounts/a.txt", loginType="qqconnect")
        invalid = self.save("g4p_accounts/b.txt", userId="")
        for path, kind in ((wx, "qq"), (qq, "wx"), (invalid, "wx")):
            before = path.read_bytes()
            with self.subTest(path=path), self.assertRaises(accounts.AccountError):
                self.add(path.stem, kind, replace_key=path.as_posix())
            self.assertEqual(path.read_bytes(), before)
        self.make_client.assert_not_called()

    def test_cancel_on_qr_or_during_qq_confirmation_stops_remaining_requests(self):
        with self.assertRaises(accounts.LoginCancelled):
            accounts.add_account("test", "wx", lambda image: self.cancel.set(), self.cancel, self.status.append)
        self.client.request_qr_code_scan_status.assert_not_called()
        self.assertEqual(self.status, [])
        self.cancel.clear()
        self.client.get_personal_auth_qq.side_effect = lambda *args: self.cancel.set()
        with self.assertRaises(accounts.LoginCancelled):
            login.qq_login_complete(self.client, Mock(), {"openid": "test"}, cancel=self.cancel)
        self.client.qq_login.assert_not_called()
        self.assertEqual(accounts.list_accounts(), [])

    def test_qq_authorization_warning_excludes_response_and_credentials(self):
        client = login.GpRequestClient(Mock(), session=Mock())
        with patch.object(client, "_post", side_effect=requests.RequestException("local-test-secret")):
            self.assertIsNone(client.get_personal_auth_qq("a", "b"))
        self.assertNotIn("local-test-secret", self.output.getvalue())

    def test_cancel_during_scan_or_verification_then_retry(self):
        self.client.request_qr_code_scan_status.side_effect = lambda *args: self.cancel.set()
        with self.assertRaises(accounts.LoginCancelled):
            self.add()
        self.client.login.assert_not_called()
        self.cancel.clear()
        self.client.request_qr_code_scan_status.side_effect = None
        def cancelled_roles():
            self.cancel.set()
            return self.roles
        self.client.get_all_roles.side_effect = cancelled_roles
        with self.assertRaises(accounts.LoginCancelled):
            self.add()
        self.assertEqual(accounts.list_accounts(), [])
        self.cancel.clear()
        self.client.get_all_roles.side_effect = None
        self.assertTrue(self.add()["valid"])

    def test_failed_check_does_not_leak_response_or_replace_account(self):
        path = self.save("LoginInfo.txt")
        original = path.read_bytes()
        self.client.get_all_roles.side_effect = [RuntimeError("local-test-secret"), [], [{"roleName": "x"}]]
        for _ in range(3):
            with self.assertRaises(accounts.AccountError) as err:
                self.add(replace_key=path.as_posix())
            self.assertNotIn("local-test-secret", str(err.exception))
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.output.getvalue(), "")

    def test_online_check_and_refresh_require_same_identity(self):
        path = self.save("LoginInfo.txt", token="old")
        key = path.as_posix()
        before = path.read_bytes()
        self.assertEqual(accounts.check_account(key)["roles"], ["角色甲", "角色乙"])
        self.client.login.side_effect = lambda code: self.info(userId="6")
        with self.assertRaisesRegex(accounts.AccountError, "身份|identity"):
            self.add(replace_key=key)
        self.assertEqual(path.read_bytes(), before)
        self.client.login.side_effect = lambda code: self.info(userId=5)
        self.assertTrue(self.add(replace_key=key)["valid"])
        self.assertNotEqual(path.read_bytes(), before)

    def test_name_created_during_scan_is_protected(self):
        def another_login():
            self.save("g4p_accounts/新账号.txt", userName="已存在")
            return self.roles
        self.client.get_all_roles.side_effect = another_login
        with self.assertRaisesRegex(accounts.AccountError, "同名|taken"):
            self.add()
        self.assertEqual(accounts.list_accounts()[0]["nickname"], "已存在")

    def test_refresh_preserves_changes_made_during_scan(self):
        path = self.save("g4p_accounts/abc.txt")
        def another_login():
            self.save(path, userName="已更新")
            return self.roles
        self.client.get_all_roles.side_effect = another_login
        with self.assertRaisesRegex(accounts.AccountError, "已变化|changed"):
            self.add(path.stem, replace_key=path.as_posix())
        self.assertEqual(accounts.list_accounts()[0]["nickname"], "已更新")
