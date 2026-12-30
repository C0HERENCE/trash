"""一键菜单语言切换的离线回归测试。"""
import re
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import all_in_one as menu
import local_video
import ui_language


class MenuLanguageTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.folder = Path(self.enter(tempfile.TemporaryDirectory()))
        self.path = self.folder / "language.txt"
        self.enter(patch.object(ui_language, "LANGUAGE_PATH", self.path))
        self.enter(patch.object(menu, "CLIP_MODE_PATH", self.folder / "mode.json"))
        self.enter(patch.object(menu, "_schedule_shutdown", side_effect=AssertionError("shutdown")))
        self.enter(patch.object(menu, "_upload_video_path", side_effect=AssertionError("upload")))
        self.enter(patch.object(menu, "run_highlight_pipeline", side_effect=AssertionError("download")))

    def run_menu(self, *choices):
        output = StringIO()
        with redirect_stdout(output), patch("builtins.input", side_effect=choices) as prompt:
            self.assertEqual(menu.main(), 0)
            self.assertEqual(prompt.call_count, len(choices))
        return output.getvalue(), [call.args[0] for call in prompt.call_args_list]

    def test_toggle_refreshes_all_options_and_persists_without_changing_clip_mode(self):
        original = b'{"mode": "human"}'
        menu.CLIP_MODE_PATH.write_bytes(original)
        text, prompts = self.run_menu("12", "0")
        english, chinese = text.split("当前剪辑模式")
        for section in (english, chinese):
            self.assertEqual(re.findall(r"^  \[(\d+)\]", section, re.M),
                             [str(i) for i in range(1, 13)] + ["0"])
        self.assertNotRegex(english, r"[\u4e00-\u9fff]")
        self.assertNotIn("epic shots", chinese.lower())
        self.assertIn("超级精彩击杀", chinese)
        for line in chinese.splitlines():
            if line.startswith("  ["):
                self.assertRegex(line, r"[\u4e00-\u9fff]")
        self.assertIn("Your choice", prompts[0])
        self.assertIn("请输入选项", prompts[1])
        self.assertEqual(self.path.read_text(), "zh")
        self.enter(patch.object(local_video, "choose_video", return_value="test.mp4"))
        self.enter(patch.object(local_video, "run", side_effect=AssertionError("edit")))
        text, _ = self.run_menu("11", "0", "10", "0", "12", "0")
        self.assertTrue(text.startswith("\n当前剪辑模式 · 只剪真人"))
        for label in ("[3] 超级精彩击杀", "[4] 设置「超级精彩击杀」筛选条件", "[1] 自动匹配", "[2] 手动校准",
                      "Current clip mode · Human players only"):
            self.assertIn(label, text)
        self.assertEqual(self.path.read_text(), "en")
        self.assertEqual(menu.CLIP_MODE_PATH.read_bytes(), original)

    def test_existing_chinese_preference_applies_to_replay_and_folder_prompts(self):
        self.path.write_text("zh")
        self.enter(patch.object(menu, "_ensure_bili_credential", return_value=object()))
        self.enter(patch.object(menu, "cookie_str_from_credential", return_value="test"))
        self.enter(patch.object(menu, "init"))
        self.enter(patch.object(menu, "get_replay_list", return_value=[{"live_key": "1"}]))
        self.enter(patch.object(menu, "_list_clip_dirs", return_value=[self.folder]))
        self.enter(patch.object(menu, "_find_merged_candidates", return_value=[self.folder / "test.mp4"]))
        self.enter(patch.object(menu, "_load_template", return_value={}))
        self.enter(patch.object(menu.bili_login, "main", return_value=0))
        recent = self.enter(patch.object(menu, "_get_recent_replay_keys", return_value=[]))
        _, prompts = self.run_menu("2", "0", "3", "0", "4", "0", "7", "3", "9", "0", "0")
        for word, prompt in zip(("回放序号", "合并", "投稿", "最近几场", "清理"), prompts[1::2]):
            self.assertIn(word, prompt)
        recent.assert_called_once_with(3)

    def test_settings_language_change_redraws_submenu_before_next_choice(self):
        def switch_back():
            self.assertEqual(ui_language.preferred_language(), "zh")
            ui_language.save_language("en")

        self.enter(patch.object(menu, "do_super_settings", side_effect=switch_back))
        text, prompts = self.run_menu("12", "11", "4", "0", "0")
        self.assertIn("请选择 1 / 2 / 3 / 4", prompts[2])
        self.assertIn("Choose 1 / 2 / 3 / 4", prompts[3])
        self.assertIn("[4] Edit epic shots filters", text)
        self.assertIn("Your choice", prompts[-1])
        self.assertFalse(menu.CLIP_MODE_PATH.exists())

    def test_unwritable_preference_keeps_language_for_current_session(self):
        with patch.object(Path, "write_text", side_effect=PermissionError("read-only")):
            text, _ = self.run_menu("12", "0")
        self.assertIn("当前会话", text)
        self.assertIn("当前剪辑模式", text)
        self.assertEqual(ui_language.preferred_language(), "en")
