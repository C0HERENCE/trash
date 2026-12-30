"""桌面端的保存位置、投稿模板与标题。配置与营地账号、剪辑规则分开。"""
from datetime import datetime
import json
from pathlib import Path
import tempfile

from ui_language import tr

SETTINGS = Path("desktop_settings.json")
FIELDS = ("replay_root", "local_root", "template_path", "title")


def read_preferences():
    data = json.loads(SETTINGS.read_text(encoding="utf-8-sig")) if SETTINGS.exists() else {}
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in FIELDS):
        raise ValueError(tr("Invalid desktop settings.", "桌面设置格式无效。"))
    return {k: data.get(k, "") for k in FIELDS}


def _custom_template(path):
    path = Path(path)
    if not path.is_absolute() or path.suffix.lower() != ".json" or not path.is_file():
        raise ValueError(tr("Select an existing JSON upload template.", "请选择已有的 JSON 投稿模板。"))
    try:
        template = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError:
        raise ValueError(tr("Invalid JSON template.", "投稿模板的 JSON 格式有误。")) from None
    if not isinstance(template, dict) or not template.get("tags") or not template.get("cover_path"):
        raise ValueError(tr("The template needs tags and cover_path.", "投稿模板需要包含 tags 和 cover_path。"))
    cover = Path(template["cover_path"])
    if not cover.is_absolute() and (path.parent / cover).is_file():
        template["cover_path"] = str(path.parent / cover)
    return template


def save_preferences(values):
    if not isinstance(values, dict) or any(k not in FIELDS or not isinstance(v, str) for k, v in values.items()):
        raise ValueError(tr("Unknown settings. Please update the EXE.", "设置字段不匹配，请使用最新版 EXE。"))
    prefs = {k: values.get(k, "").strip() for k in FIELDS}
    if prefs["template_path"]:
        _custom_template(prefs["template_path"])
    upload_title(prefs["title"], 1700000000)
    for key in ("replay_root", "local_root"):
        if not prefs[key]:
            continue
        path = Path(prefs[key])
        if not path.is_absolute() or path.is_file():
            raise ValueError(tr("Choose a folder with an absolute path.", "请选择完整的目录路径。"))
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
        prefs[key] = str(path.resolve())
    temp = SETTINGS.with_suffix(".json.tmp")
    temp.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(SETTINGS)
    return prefs


def upload_template():
    prefs = read_preferences()
    if prefs["template_path"]:
        template = _custom_template(prefs["template_path"])
    else:
        from all_in_one import _load_template
        template = _load_template()
    if prefs["title"]:
        template = {**template, "title": prefs["title"]}
    return template


def upload_title(pattern, started):
    when = datetime.fromtimestamp(started) if started else datetime.now()
    pattern = (pattern or "").strip()
    result = (pattern.replace("{date}", when.strftime("%Y-%m-%d")).replace("{time}", when.strftime("%H:%M"))
              if pattern else f"回放 {when:%Y年%m月%d日}")
    if len(result) > 80 or "\n" in result or "\r" in result:
        raise ValueError(tr("The upload title must be a single line of up to 80 characters.",
                            "投稿标题展开日期和时间后不能超过 80 个字，且不能换行。"))
    return result


def upload_description(movie, template):
    from clip_catalog import movie_description
    intro = (template.get("description") or "").strip()
    times = movie_description(movie)
    text = "\n\n".join(part for part in (intro, times) if part)
    if len(text) > 2000:
        # 不截断时间点或用户的文案，完整清单仍然留在片段目录。
        raise ValueError(tr("The description exceeds 2,000 characters. Review the template and timestamps.",
                            "投稿简介超过 2000 个字，请调整模板或筛选条件。完整时间点已保存在片段目录。"))
    return text
