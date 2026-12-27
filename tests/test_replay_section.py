"""离线验证上传回执和归集请求，不访问 B 站。"""
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import all_in_one as menu
from bilibili import replay_section as section


def response(data=None, code=0):
    obj = Mock()
    obj.json.return_value = {"code": code, "data": data}
    return obj


class ReplaySectionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.config = dict(enabled=True, mid=11, season_id=22, section_id=33, title="精彩片段")
        self.template = dict(replay_section=self.config, tags=["FPS"], cover_path=__file__)
        self.cred = SimpleNamespace(dedeuserid="11", bili_jct="fake")
        self.title = "回放 2026年03月21日"
        self.receipt = dict(aid=44, bvid="BV1abcdefghj")
        self.target = dict(id=33, seasonId=22, title="精彩片段")
        self.empty = response(dict(section=self.target, episodes=[]))
        self.full = response(dict(section=self.target, episodes=[self.receipt]))
        self.get = self.stack.enter_context(patch.object(section.requests, "get"))
        self.post = self.stack.enter_context(patch.object(section.requests, "post", return_value=response()))
        self.stack.enter_context(patch.object(section, "cookie_str_from_credential", return_value="dummy"))
        self.stack.enter_context(patch.object(section.time, "sleep"))
        self.stack.enter_context(patch("builtins.print"))

    def run_join(self, **kwargs):
        return section.add_replay(self.template, self.cred, self.title, self.receipt, 55, **kwargs)

    def test_duplicate_or_existing_membership(self):
        self.get.side_effect = [self.full, self.empty, response({"id": 22})]
        self.assertTrue(self.run_join())
        self.assertFalse(self.run_join())
        self.post.assert_not_called()

    def test_dry_run(self):
        self.get.side_effect = [self.empty, response(code=-404)]
        self.assertTrue(self.run_join(check=True))
        self.post.assert_not_called()

    def test_skip_disabled_wrong_account_and_wrong_title(self):
        self.config["enabled"] = False
        self.assertTrue(self.run_join())
        self.config["enabled"] = True
        self.cred.dedeuserid = "12"
        self.assertFalse(self.run_join())
        self.cred.dedeuserid = "11"
        for self.title in ("精彩片段 2026年03月21日", "回放 2026年03月21日精选", "回放 2026年02月30日"):
            self.assertFalse(self.run_join())
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_wrong_section(self):
        self.target["title"] = "日常记录"
        self.get.return_value = self.empty
        self.assertFalse(self.run_join())
        self.post.assert_not_called()

    def test_timeout_verified_without_reposting(self):
        self.get.side_effect = [self.empty, response(code=-404), self.empty, self.full]
        self.post.side_effect = section.requests.Timeout()
        self.assertTrue(self.run_join())
        self.assertEqual(self.post.call_count, 1)

    def test_unverified_is_not_success(self):
        self.get.side_effect = [self.empty, response(code=-404)] + [self.empty] * 3
        self.assertFalse(self.run_join())
        self.assertEqual(self.post.call_count, 1)

    def test_live_replay_collection_failure_never_reuploads(self):
        self.get.side_effect = [self.empty, response(code=-404)] + [self.empty] * 3
        self.post.side_effect = section.requests.Timeout()
        self.stack.enter_context(patch.object(menu, "_ensure_bili_credential", return_value=self.cred))
        self.stack.enter_context(patch.object(menu.alert, "send_alert"))
        self.stack.enter_context(patch.object(menu.video_uploader, "VideoMeta"))
        make = self.stack.enter_context(patch.object(menu.video_uploader, "VideoUploader"))

        async def start():
            callback = make.return_value.add_event_listener.call_args.args[1]
            callback(dict(name="PRE_SUBMIT", data=[dict(videos=[dict(cid=55)])]))
            return self.receipt

        make.return_value.start = start
        self.assertEqual(menu._upload_video_path(Path(__file__), self.template), 0)
        self.assertEqual(make.call_count, 1)
        self.assertEqual(self.post.call_count, 1)

    def test_real_uploader_event_and_receipt_before_join(self):
        # 保留 SDK 的 _main、_submit 和 PRE_SUBMIT 分发，替换文件传输和网络边界。
        sdk = menu.video_uploader
        job = Mock(credential=self.cred)
        self.get.side_effect = [self.empty, response(code=-404), self.full]
        async def submitted():
            return self.receipt

        def posted(*args, **kwargs):
            job.save.assert_called_once_with(self.receipt)
            return response()

        self.post.side_effect = posted
        self.stack.enter_context(patch.object(menu.alert, "send_alert"))
        self.stack.enter_context(patch.object(sdk.Picture, "from_file", return_value=sdk.Picture()))
        self.stack.enter_context(patch.object(sdk.VideoUploader, "_upload_page", return_value=dict(cid=55, filename="demo")))
        self.stack.enter_context(patch.object(sdk.VideoUploader, "_upload_cover", return_value="cover"))
        api = self.stack.enter_context(patch.object(sdk, "Api"))
        api.return_value.update_params.return_value.update_data.return_value.result = submitted()
        status = menu._upload_video_path(Path(__file__), self.template,
                                         datetime(2026, 3, 21).timestamp(), local_job=job)
        self.assertEqual(status, 0)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(job.before_submit.call_args.args[0][0]["videos"][0]["cid"], 55)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.post.call_args.args[0], section.BASE + "section/episodes/add")
        self.assertEqual(self.post.call_args.kwargs["json"], dict(sectionId=33, csrf="fake",
                         episodes=[dict(aid=44, cid=55, title=self.title)]))
