"""使用临时文件和模拟服务核对账号选择，不发起任何真实登录。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import main
from game_for_peace.account import AccountManager


class AccountStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.fallback = self.root / "LoginInfo.txt"
        default = patch.object(main, "LOGIN_INFO_PATH", self.fallback)
        default.start()
        self.addCleanup(default.stop)

    async def test_status_and_battles_choose_same_account(self):
        wx, qq = self.root / "wx.txt", self.root / "qq.txt"
        AccountManager(wx).save_login_info(dict(token="test", userName="A", userId=1))
        AccountManager(qq).save_login_info(dict(token="test", userName="B", userId=2, loginType="qqconnect"))
        os.utime(wx, (100, 100))
        os.utime(qq, (200, 200))
        with patch.object(main, "list_account_paths", return_value=[wx, qq]), \
                patch.object(main, "g4p_login") as login:
            login.return_value.account_manager.role_list = []
            self.assertEqual(await main.get_status(), dict(logged_in=True, account="qq", login_type="qq"))
            self.assertEqual(await main.get_recent_battles(), dict(count=0, battles=[]))
            login.assert_called_once_with(account_path=qq, interactive=False)
            qq.write_text("[]", encoding="utf-8")
            self.assertEqual(await main.get_status(), dict(logged_in=True, account="wx", login_type="wx"))

    async def test_missing_account_does_not_start_interactive_login(self):
        with patch.object(main, "list_account_paths", return_value=[]), patch.object(main, "g4p_login") as login:
            self.assertFalse((await main.get_status())["logged_in"])
            with self.assertRaises(main.HTTPException) as error:
                await main.get_recent_battles()
            self.assertEqual(error.exception.status_code, 401)
            login.assert_not_called()
            AccountManager(self.fallback).save_login_info(dict(token="test", userName="A", userId=1))
            self.assertEqual(main.resolve_account_path(), self.fallback)

    async def test_qq_login_requires_local_page_and_does_not_overwrite_wechat(self):
        path = self.root / "qq.txt"
        origin = "http://127.0.0.1:8000"
        transport = httpx.ASGITransport(app=main.app)
        with patch.object(main, "make_account_path", return_value=path), \
                patch.object(main, "GpRequestClient"), patch.object(main, "qq_qr_login_flow") as scan:
            async with httpx.AsyncClient(transport=transport, base_url=origin) as client:
                endpoint = "/api/qq/login"
                refused = await client.post(endpoint, headers={"origin": "https://example.org"})
                self.assertEqual(refused.status_code, 403)
                scan.assert_not_called()
                allowed = await client.post(endpoint, headers={"origin": origin})
                self.assertEqual(allowed.json(), {"ok": True})
                scan.assert_called_once()
                self.assertEqual(scan.call_args.args[1].login_type, "qq")
                AccountManager(path).save_login_info(dict(loginType="wx", userName="A"))
                blocked = await client.post(endpoint, headers={"origin": origin})
                self.assertEqual(blocked.status_code, 409)
                self.assertEqual(scan.call_count, 1)
