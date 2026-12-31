"""在隐藏的 Tk 窗口中检查切换语言，不读写用户设置。"""
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

import super_dialog as dialog
import super_settings as cfg
import ui_language
from super_dialog_zh import FIELD_LABELS, GROUP_TITLES, RULE_HINTS


def widgets(parent, kind):
    for child in parent.winfo_children():
        if isinstance(child, kind):
            yield child
        yield from widgets(child, kind)


def find(parent, kind, text):
    return next(w for w in widgets(parent, kind) if w.cget("text") == text)


class DialogLanguageTests(unittest.TestCase):
    def test_translation_coverage(self):
        self.assertEqual(set(FIELD_LABELS), set(cfg.FIELDS))
        self.assertEqual(set(GROUP_TITLES), {g["title"] for g in cfg.GROUPS})
        self.assertEqual(set(RULE_HINTS), {k for k, rule in cfg.RULES.items() if rule["hint"]})
        self.assertTrue(all(r["event_name"] for r in cfg.RULES.values()))
        with self.assertRaises(cfg.SettingsError) as error:
            cfg.validate_settings(dict(cfg.DEFAULTS, team=dict(cfg.DEFAULTS["team"], rules=[])))
        self.assertIn("Team Deathmatch", str(error.exception))
        self.assertIn("团队竞技", error.exception.zh)

    def test_switch_keeps_drafts_and_cancel_keeps_only_language(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(ui_language, "LANGUAGE_PATH", Path(temp) / "language.txt"), \
                patch.object(cfg, "SETTINGS_PATH", Path(temp) / "rules.json"), \
                patch.object(dialog, "_place"), patch.object(tk.Misc, "grab_set"), \
                patch.object(dialog.messagebox, "showerror") as error:
            self.assertEqual(ui_language.preferred_language(), "en")

            def switch(window):
                self.assertEqual(window.title(), "epic shots settings")
                modes, classic, team = widgets(window, ttk.Notebook)
                modes.select(1)
                team.select(1)
                before = next(widgets(window, ttk.Spinbox))
                before.set("17")
                find(classic, ttk.Checkbutton, "Kill streak").invoke()
                find(window, ttk.Radiobutton, "简体中文").invoke()
                self.assertEqual(window.title(), "超级精彩击杀设置")
                self.assertEqual(modes.index("current"), 1)
                self.assertEqual(team.tab("current", "text"), "反击与伤害")
                self.assertEqual(before.get(), "17")
                self.assertTrue(find(classic, ttk.Checkbutton, "不死连杀").instate(["selected"]))

                def pick(child):
                    find(child, ttk.Checkbutton, "蜜獾").invoke()
                    find(child, ttk.Button, "使用所选").invoke()

                with patch.object(tk.Misc, "wait_window", pick):
                    find(classic, ttk.Button, "选择型号 · M24、AWM").invoke()
                find(window, ttk.Radiobutton, "English").invoke()
                self.assertTrue(any("Honey Badger" in b.cget("text") for b in widgets(classic, ttk.Button)))
                self.assertTrue(find(classic, ttk.Checkbutton, "Kill streak").instate(["selected"]))
                before.set("")
                find(window, ttk.Radiobutton, "简体中文").invoke()
                self.assertEqual(before.get(), "")
                find(window, ttk.Button, "保存全部设置").invoke()
                self.assertIn("提前", error.call_args.args[1])
                find(window, ttk.Button, "取消").invoke()

            with patch.object(tk.Misc, "wait_window", switch):
                self.assertFalse(dialog.edit_settings())
            self.assertFalse(cfg.SETTINGS_PATH.exists())
            self.assertEqual(ui_language.preferred_language(), "zh")

            def reopen(window):
                self.assertEqual(window.title(), "超级精彩击杀设置")
                self.assertEqual(next(widgets(window, ttk.Spinbox)).get(), "12")
                find(window, ttk.Button, "保存全部设置").invoke()

            with patch.object(tk.Misc, "wait_window", reopen):
                self.assertTrue(dialog.edit_settings())
            self.assertEqual(cfg.load_settings(), cfg.DEFAULTS)
