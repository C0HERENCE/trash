"""一键菜单和桌面设置共用语言偏好，不改变独立脚本和网页的默认语言。"""
from contextlib import contextmanager
import os
from pathlib import Path

LANGUAGE_PATH = Path(__file__).with_name("epic_shots_language.txt")
# 合并脚本在独立进程中运行，由主菜单传入本次任务的语言。
_active = os.environ.get("G4P_MENU_LANGUAGE")
_MODES_ZH = {"human": "只剪真人", "all": "都剪辑（真人和人机）", "super": "epic shots（按规则筛选）"}


def preferred_language():
    if _active is not None:
        return _active
    try:
        if LANGUAGE_PATH.read_text(encoding="utf-8-sig").strip() == "zh":
            return "zh"
    except (OSError, UnicodeError):
        pass
    return "en"


@contextmanager
def menu_session():
    global _active
    previous = _active
    _active = preferred_language()
    try:
        yield
    finally:
        _active = previous


def save_language(code):
    global _active
    if code not in ("zh", "en"):
        raise ValueError("Unsupported language.")
    if _active is not None:
        _active = code
    LANGUAGE_PATH.write_text(code, encoding="utf-8")


def tr(english, chinese):
    return chinese if _active == "zh" else english


def mode_name(mode):
    from clip_labels import CLIP_MODES
    return tr(CLIP_MODES, _MODES_ZH)[mode]
