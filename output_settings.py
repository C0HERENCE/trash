"""桌面端的保存位置、投稿模板与标题。配置与营地账号、剪辑规则分开。"""
from datetime import datetime
import json
import re
from pathlib import Path
import tempfile

from ui_language import tr
from processing_limits import DEFAULTS as WORKER_DEFAULTS, validate_limits

SETTINGS = Path("desktop_settings.json")
TIMING_DEFAULTS = {"human_before": "12", "human_after": "5", "bot_before": "5", "bot_after": "2"}
DEFAULTS = {**TIMING_DEFAULTS, **WORKER_DEFAULTS, "download_workers": "4"}
FIELDS = ("replay_root", "local_root", "template_path", "title", *DEFAULTS)


def download_workers(prefs):
    value = prefs.get("download_workers", "4")
    if value not in tuple("12345678"):
        raise ValueError(tr("Choose 1–8 parallel downloads.", "并行下载数须为 1 至 8。"))
    return int(value)


def clip_timing(prefs):
    from clip_labels import ClipTiming
    pairs = []
    for key, en, zh in (("human", "Players", "真人"), ("bot", "Bots", "人机")):
        values = [prefs[key + side] for side in ("_before", "_after")]
        if any(not v.isascii() or not v.isdecimal() or len(v) > 3 or int(v) > 600 for v in values):
            raise ValueError(tr(f"{en}: enter whole seconds from 0 to 600.", f"{zh}时长请输入 0 到 600 之间的整数秒。"))
        pair = tuple(map(int, values))
        if not any(pair):
            raise ValueError(tr(f"{en}: both durations cannot be zero.", f"{zh}的提前和延后秒数不能同时为 0。"))
        pairs.append(pair)
    return ClipTiming(*pairs)


def read_preferences():
    data = json.loads(SETTINGS.read_text(encoding="utf-8-sig")) if SETTINGS.exists() else {}
    if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in FIELDS):
        raise ValueError(tr("Invalid desktop settings.", "桌面设置格式无效。"))
    prefs = {k: data.get(k, DEFAULTS.get(k, "")) for k in FIELDS}
    prefs["upload"] = data.get("upload", {})
    return prefs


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


UPLOAD_FLAGS = ("original", "no_reprint", "recreate", "open_elec", "up_selection_reply",
                "up_close_danmu", "up_close_reply", "lossless_music", "dolby", "watermark")
UPLOAD_TEXT = ("cover_path", "description", "source", "dynamic")
SECTION_KEYS = ("mid", "season_id", "section_id", "title")


def upload_form(path="", changes=None):
    """Only expose editable template fields to the desktop. Never rewrite the template."""
    if path:
        template = _custom_template(path)
    else:
        default = Path("bilibili/upload_template.json")
        template = json.loads(default.read_text(encoding="utf-8-sig")) if default.is_file() else {}
    if not isinstance(template, dict):
        raise ValueError(tr("Invalid upload template.", "投稿模板格式无效。"))
    tags = template.get("tags", [])
    form = {k: str(template.get(k) or "") for k in UPLOAD_TEXT}
    form.update({k: "1" if template.get(k, k == "original") else "0" for k in UPLOAD_FLAGS})
    form.update(tid=str(template.get("tid", 4)), tags=", ".join(map(str, tags)) if isinstance(tags, list) else str(tags))
    section = template.get("replay_section") or {}
    if not isinstance(section, dict):
        raise ValueError(tr("Invalid collection settings.", "合集配置格式无效。"))
    form["section_enabled"] = "1" if section.get("enabled") else "0"
    form.update({"collection_" + k: str(section.get(k) or "") for k in SECTION_KEYS})
    delay = template.get("delay_time")
    form["schedule"] = datetime.fromtimestamp(delay).strftime("%Y-%m-%d %H:%M") if isinstance(delay, int) and delay else ""
    form.update(changes or {})
    return form


def _upload_changes(changes, template):
    result = {}
    section = dict(template.get("replay_section") or {})
    for key, value in changes.items():
        if key in UPLOAD_FLAGS or key == "section_enabled":
            if value not in ("0", "1"):
                raise ValueError(tr("Invalid upload option.", "投稿开关设置无效。"))
            if key == "section_enabled":
                section["enabled"] = value == "1"
            else:
                result[key] = value == "1"
        elif key in UPLOAD_TEXT:
            result[key] = value
        elif key == "tid":
            if not value.isdecimal() or int(value) <= 0:
                raise ValueError(tr("Enter a valid category ID.", "分区 ID 必须是正整数。"))
            result[key] = int(value)
        elif key == "tags":
            result[key] = list(dict.fromkeys(t.strip() for t in re.split(r"[,，]", value) if t.strip()))
            if not result[key]:
                raise ValueError(tr("Add at least one tag.", "请至少填写一个标签。"))
        elif key == "schedule":
            try:
                result["delay_time"] = int(datetime.strptime(value, "%Y-%m-%d %H:%M").timestamp()) if value else None
            except (ValueError, OSError, OverflowError):
                raise ValueError(tr("Use YYYY-MM-DD HH:MM.", "定时发布请使用 年-月-日 时:分 格式。")) from None
        elif key.startswith("collection_") and key[11:] in SECTION_KEYS:
            field = key[11:]
            if field != "title" and value and not value.isdecimal():
                raise ValueError(tr("Use numeric collection IDs.", "合集相关 ID 请填写数字。"))
            section[field] = value if field == "title" else int(value or 0)
        else:
            raise ValueError(tr("Unknown upload option.", "未知的投稿设置。"))
    if any(k.startswith("collection_") or k == "section_enabled" for k in changes):
        if section.get("enabled") and (not section.get("title") or any(
                not str(section.get(k)).isdecimal() or int(section[k]) <= 0 for k in SECTION_KEYS[:3])):
            raise ValueError(tr("Complete all collection fields.", "请填写投稿账号 UID、合集 ID、小节 ID 和小节名称。"))
        result["replay_section"] = section
    merged = {**template, **result}
    if "cover_path" in result and not Path(result["cover_path"]).is_file():
        raise ValueError(tr("Choose an existing cover image.", "请选择存在的封面图片。"))
    if len(result.get("dynamic", "")) > 233 or len(result.get("description", "")) > 2000:
        raise ValueError(tr("Description or post text is too long.", "简介不能超过 2000 字，动态文案不能超过 233 字。"))
    if not merged.get("original", True) and not merged.get("source") and changes.keys() & {"original", "source"}:
        raise ValueError(tr("Enter the original source.", "转载稿件请填写来源。"))
    if merged.get("up_close_reply") and merged.get("up_selection_reply") and changes.keys() & {"up_close_reply", "up_selection_reply"}:
        raise ValueError(tr("Disable featured comments before closing comments.", "关闭评论时不能同时开启精选评论。"))
    return result


def save_preferences(values):
    if not isinstance(values, dict) or any(k not in FIELDS or not isinstance(v, str) for k, v in values.items() if k != "upload"):
        raise ValueError(tr("Unknown settings. Please update the EXE.", "设置字段不匹配，请使用最新版 EXE。"))
    prefs = {k: values.get(k, DEFAULTS.get(k, "")).strip() for k in FIELDS}
    clip_timing(prefs)
    download_workers(prefs)
    validate_limits(prefs)
    changes = values.get("upload", {})
    if not isinstance(changes, dict) or not all(isinstance(v, str) for v in changes.values()):
        raise ValueError(tr("Invalid upload settings.", "投稿设置格式无效。"))
    base = upload_form(prefs["template_path"])
    prefs["upload"] = {k: v.strip() for k, v in changes.items() if base.get(k) != v.strip()}
    if prefs["upload"]:
        template = _custom_template(prefs["template_path"]) if prefs["template_path"] else _default_template()
        _upload_changes(prefs["upload"], template)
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


def _default_template():
    from all_in_one import _load_template
    return _load_template()


def upload_template():
    prefs = read_preferences()
    if prefs["template_path"]:
        template = _custom_template(prefs["template_path"])
    else:
        template = _default_template()
    if prefs["upload"]:
        template = {**template, **_upload_changes(prefs["upload"], template)}
    if prefs["upload"].get("schedule") and not 7200 <= template["delay_time"] - datetime.now().timestamp() <= 15 * 86400:
        raise ValueError(tr("Schedule between 2 hours and 15 days ahead.", "定时发布时间须在投稿后 2 小时至 15 天内，请更新或清空定时设置。"))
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
