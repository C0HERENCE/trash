"""本地视频与直播回放共用的 epic shots 设置。"""
import tkinter as tk
from tkinter import font, messagebox, ttk

from super_dialog_zh import FIELD_LABELS, GROUP_TITLES, RULE_HINTS
from super_settings import DEFAULTS, FIELDS, GROUPS, load_settings, save_settings
from ui_language import preferred_language, save_language
from weapon_catalog import WEAPON_GROUPS, weapon_display_name, weapon_tokens


_dialog = None
_MODES = {"classic": ("Classic (ranked and unranked)", "经典（计分 / 不计分）"),
          "team": ("Team Deathmatch", "团队竞技")}


class _Language:
    """只更新控件文案，保留两个玩法的输入、勾选和当前页。"""

    def __init__(self, code):
        self.code = code
        self.updates = []

    def __call__(self, english, chinese):
        return chinese if self.code == "zh" else english

    def bind(self, widget, english, chinese):
        self.updates.append(lambda: widget.configure(text=self(english, chinese)))
        return widget

    def weapon(self, name):
        return self(weapon_display_name(name), name)

    def refresh(self, code):
        self.code = code
        for update in self.updates:
            update()


def _place(window, unit):
    window.update_idletasks()
    screen_w, screen_h = window.winfo_screenwidth(), window.winfo_screenheight()
    width = min(screen_w - 2 * unit, window.winfo_reqwidth())
    height = min(screen_h - 5 * unit, window.winfo_reqheight())
    window.geometry(f"{width}x{height}+{(screen_w-width)//2}+{(screen_h-height)//2-unit}")
    window.minsize(min(width, 32 * unit), min(height, 18 * unit))
    window.deiconify()
    window.grab_set()
    window.focus_set()


def _scroll(page, unit):
    canvas = tk.Canvas(page, highlightthickness=0, background=ttk.Style(page).lookup("TFrame", "background"),
                       width=unit * 36, height=unit * 18, yscrollincrement=unit)
    bar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
    bar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    canvas.configure(yscrollcommand=bar.set)
    body = ttk.Frame(canvas, padding=unit // 3)
    item = canvas.create_window(0, 0, window=body, anchor="nw")
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))
    body.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox(item)))

    def wheel(event):
        if body.winfo_viewable():
            canvas.yview_scroll(-3 if event.delta > 0 else 3, "units")

    def reveal(event):
        if str(event.widget).startswith(str(body) + "."):
            top = event.widget.winfo_rooty() - canvas.winfo_rooty()
            bottom = top + event.widget.winfo_height() - canvas.winfo_height()
            if top < 0 or bottom > 0:
                canvas.yview_scroll(top // unit if top < 0 else bottom // unit + 1, "units")

    window = page.winfo_toplevel()
    window.bind("<MouseWheel>", wheel, add="+")
    window.bind("<FocusIn>", reveal, add="+")
    return canvas, body


def _choose_weapons(parent, mode, value, unit, ui):
    """武器选择器只改当前玩法的草稿，取消后保留原选择。"""
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.transient(parent)
    dialog.title(f"{ui('Choose weapons', '选择武器型号')} · {ui(*_MODES[mode])}")
    frame = ttk.Frame(dialog, padding=unit // 2)
    frame.pack(fill="both", expand=True)
    tokens = weapon_tokens(value.get())
    choices = {name: tk.BooleanVar(dialog, name in tokens)
               for names in WEAPON_GROUPS.values() for name in names}
    group_states = {title: tk.BooleanVar(dialog) for title in WEAPON_GROUPS}
    group_checks = {}
    custom = tk.StringVar(dialog, ", ".join(x for x in tokens if x not in choices))
    query = tk.StringVar(dialog)
    count = tk.StringVar(dialog)
    visible = []
    gap = max(3, unit // 3)

    def selected():
        names = [name for name, checked in choices.items() if checked.get()]
        return weapon_tokens(", ".join([*names, custom.get()]))

    def update_count(*_):
        total = len(selected())
        count.set(ui(f"{total} selected", f"已选 {total} 种"))
        for title, check in group_checks.items():
            names = WEAPON_GROUPS[title]
            n = sum(choices[name].get() for name in names)
            group_states[title].set(n == len(names))
            check.configure(text=f"{ui.weapon(title)}   {ui('Select all', '全选本类')} ({n}/{len(names)})")
            check.state(["alternate" if 0 < n < len(names) else "!alternate"])

    def toggle_group(title):
        checked = group_states[title].get()
        for name in WEAPON_GROUPS[title]:
            choices[name].set(checked)
        update_count()

    def check_all(checked):
        for name in visible if checked else choices:
            choices[name].set(checked)
        if not checked:
            custom.set("")
        update_count()

    def confirm():
        value.set(", ".join(selected()))
        dialog.destroy()

    toolbar = ttk.Frame(frame)
    toolbar.pack(fill="x", pady=(0, gap))
    ttk.Label(toolbar, text=ui("Search by name or category", "搜索型号或分类")).pack(side="left")
    ttk.Button(toolbar, text=ui("Clear all", "清空全部"), command=lambda: check_all(False)).pack(side="right")
    ttk.Button(toolbar, text=ui("Select results", "全选搜索结果"),
               command=lambda: check_all(True)).pack(side="right", padx=(0, gap))
    search = ttk.Entry(toolbar, textvariable=query)
    search.pack(side="left", fill="x", expand=True, padx=gap)
    buttons = ttk.Frame(frame)
    buttons.pack(side="bottom", fill="x", pady=(unit // 2, 0))
    ttk.Label(buttons, textvariable=count).pack(side="left")
    ttk.Button(buttons, text=ui("Apply selection", "使用所选"), command=confirm).pack(side="right")
    ttk.Button(buttons, text=ui("Cancel", "取消"), command=dialog.destroy).pack(side="right", padx=gap)
    extra = ttk.Frame(frame)
    extra.pack(side="bottom", fill="x", pady=(unit // 2, 0))
    ttk.Label(extra, text=ui("Custom weapons (comma-separated)", "自填型号（逗号分隔）")).pack(side="left")
    ttk.Entry(extra, textvariable=custom).pack(side="left", fill="x", expand=True, padx=(gap, 0))
    canvas, body = _scroll(frame, unit)
    face = font.nametofont("TkDefaultFont", root=dialog)

    def refresh(*_):
        group_checks.clear()
        for child in body.winfo_children():
            child.destroy()
        visible.clear()
        pattern = query.get().strip().casefold()

        def matches_query(name):
            return pattern in name.casefold() or pattern in weapon_display_name(name).casefold()

        for title, names in WEAPON_GROUPS.items():
            matches = names if matches_query(title) else [n for n in names if matches_query(n)]
            if not matches:
                continue
            visible.extend(matches)
            group = ttk.LabelFrame(body, padding=gap)
            check = ttk.Checkbutton(group, variable=group_states[title],
                                    command=lambda title=title: toggle_group(title))
            group_checks[title] = check
            group.configure(labelwidget=check)
            group.pack(fill="x", pady=(0, gap))
            width = max(face.measure(ui.weapon(n)) for n in matches) + 2 * unit
            columns = max(1, min(4, 28 * unit // width))
            for i, name in enumerate(matches):
                item = ttk.Checkbutton(group, text=ui.weapon(name), variable=choices[name], command=update_count)
                item.grid(row=i // columns, column=i % columns, sticky="w")
                group.columnconfigure(i % columns, weight=1, uniform="model")
        if not visible:
            ttk.Label(body, text=ui("No matches. Enter a custom weapon below.",
                                    "没有匹配的型号，可在下方手动填写。")).pack(anchor="w")
        update_count()
        canvas.yview_moveto(0)

    refresh()
    query.trace_add("write", refresh)
    custom.trace_add("write", update_count)
    dialog.bind("<Escape>", lambda e: dialog.destroy())
    _place(dialog, unit)
    search.focus_set()
    dialog.wait_window()
    parent.grab_set()


def _profile(modes, mode, unit, ui):
    window = modes.winfo_toplevel()
    gap = max(3, unit // 4)
    frame = ttk.Frame(modes, padding=(gap, 0, gap, gap))
    modes.add(frame, text=ui(*_MODES[mode]))
    flags = {k: tk.BooleanVar(window) for k in ("enabled", "human_only")}
    rules = {}
    values = {k: tk.StringVar(window) for k in FIELDS}
    inputs = {}

    def mark_enabled(*_):
        status = ui("On", "已启用") if flags["enabled"].get() else ui("Off", "已关闭")
        modes.tab(frame, text=f"{ui(*_MODES[mode])}  ·  {status}")

    flags["enabled"].trace_add("write", mark_enabled)
    ui.updates.append(mark_enabled)

    def field(row, key, tab=None, canvas=None):
        spec = FIELDS[key]
        if key == "weapons":
            def preview(*_):
                names = weapon_tokens(values[key].get())
                summary = ui(", ", "、").join(ui.weapon(name) for name in names[:2])
                if len(names) > 2 or len(summary) > ui(24, 15):
                    summary = ui(f"{summary[:20]}… ({len(names)} selected)", f"{summary[:12]}… 共 {len(names)} 种")
                button.configure(text=ui(f"Choose weapons · {summary or 'None selected'}",
                                         f"选择型号 · {summary or '未选择'}"))

            button = ttk.Button(row, command=lambda: _choose_weapons(window, mode, values[key], unit, ui))
            button.pack(side="left")
            values[key].trace_add("write", preview)
            ui.updates.append(preview)
            return

        ui.bind(ttk.Label(row), spec["label"], FIELD_LABELS[key]).pack(side="left", padx=(0, gap))
        if spec["type"] == "number":
            width = max(5, len(str(spec["max"])) + (4 if spec.get("step", 1) < 1 else 1))
            control = ttk.Spinbox(row, width=width, textvariable=values[key],
                                  from_=spec["min"], to=spec["max"], increment=spec.get("step", 1))

            def scroll_rules(event):
                # 鼠标恰好停在数值框上时，滚动页面不能顺带修改阈值。
                if canvas is not None:
                    canvas.yview_scroll(-3 if event.delta > 0 else 3, "units")
                return "break"

            control.bind("<MouseWheel>", scroll_rules)
        else:
            control = ttk.Entry(row, width=22, textvariable=values[key])
        control.pack(side="left", padx=(0, 2 * gap))
        inputs[key] = tab, control

    scope = ttk.Frame(frame)
    scope.pack(fill="x", pady=gap)
    ui.bind(ttk.Checkbutton(scope, variable=flags["enabled"]), "Enable this mode", "启用此玩法").pack(side="left")
    ui.bind(ttk.Checkbutton(scope, variable=flags["human_only"]), "Limit opponent events to human players",
            "只选真人对手（仅影响对敌事件）").pack(side="left", padx=unit)
    timing = ttk.Frame(frame)
    timing.pack(fill="x", pady=(0, gap))
    field(timing, "before")
    field(timing, "after")
    book = ttk.Notebook(frame)
    book.pack(fill="both", expand=True)

    def update_tabs():
        for index, group in enumerate(GROUPS):
            title = group["title"]
            book.tab(index, text=ui(title, GROUP_TITLES[title]))

    ui.updates.append(update_tabs)
    for tab, group in enumerate(GROUPS):
        page = ttk.Frame(book)
        book.add(page)
        canvas, body = _scroll(page, unit)
        for index, rule in enumerate(group["rules"]):
            if mode == "team" and rule.get("classic_only"):
                continue
            if index:
                ttk.Separator(body).pack(fill="x", pady=max(2, gap // 2))
            row = ttk.Frame(body)
            row.pack(fill="x")
            key = rule["key"]
            rules[key] = tk.BooleanVar(window)
            ui.bind(ttk.Checkbutton(row, variable=rules[key]), rule["label"],
                    rule["event_name"]).pack(side="left", padx=(0, 2 * gap))
            if "weapons" in rule.get("fields", []):
                row = ttk.Frame(body)
                row.pack(fill="x", padx=(unit, 0), pady=(gap, 0))
            for name in rule.get("fields", []):
                field(row, name, tab, canvas)
            if rule.get("hint"):
                hint = ui.bind(ttk.Label(body, foreground="#536272", wraplength=unit * 34),
                               rule["hint"], RULE_HINTS[key])
                hint.pack(fill="x", padx=(unit, 0))
                hint.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(1, e.width)))

    def show(settings):
        for key, var in {**values, **flags}.items():
            var.set(settings[key])
        for key, var in rules.items():
            var.set(key in settings["rules"])

    def read():
        result = {k: v.get() for k, v in flags.items()}
        result["rules"] = [k for k, v in rules.items() if v.get()]
        for key, var in values.items():
            value = var.get().strip()
            spec = FIELDS[key]
            if spec["type"] == "number":
                decimal = spec.get("step", 1) < 1
                try:
                    value = float(value) if decimal else int(value)
                    if not spec["min"] <= value <= spec["max"]:
                        raise ValueError
                except ValueError:
                    modes.select(frame)
                    tab, control = inputs[key]
                    if tab is not None:
                        book.select(tab)
                    control.focus_set()
                    kind = "a number" if decimal else "a whole number"
                    raise ValueError(ui(
                        f"{spec['label']} must be {kind} from {spec['min']} to {spec['max']}.",
                        f"{FIELD_LABELS[key]}应为 {spec['min']}～{spec['max']} 的{'数值' if decimal else '整数'}。"
                    )) from None
            result[key] = value
        return result

    return show, read


def _edit(window):
    ui = _Language(preferred_language())
    language = tk.StringVar(window, ui.code)
    ui.updates.append(lambda: window.title(ui("epic shots settings", "超级精彩击杀设置")))
    unit = font.nametofont("TkDefaultFont", root=window).metrics("linespace")
    gap = max(3, unit // 3)
    frame = ttk.Frame(window, padding=unit // 2)
    frame.pack(fill="both", expand=True)

    def change_language():
        if language.get() == ui.code:
            return
        ui.refresh(language.get())
        # 显示偏好独立于剪辑规则，切换时不读取或保存正在编辑的表单。
        try:
            save_language(ui.code)
        except OSError as exc:
            messagebox.showwarning(ui("Language preference", "语言偏好"),
                                   ui("Language changed for this session only.", "语言仅在本次打开窗口时生效。")
                                   + f"\n{exc}", parent=window)

    header = ttk.Frame(frame)
    header.pack(fill="x", pady=(0, gap))
    languages = ttk.Frame(header)
    languages.pack(side="right", padx=(gap, 0))
    for code, name in (("en", "English"), ("zh", "简体中文")):
        ttk.Radiobutton(languages, text=name, value=code, variable=language,
                        command=change_language).pack(side="left", padx=(gap, 0))
    intro = ui.bind(ttk.Label(header, wraplength=unit * 26),
                    "Enable either mode or both. Any selected rule can trigger a clip.",
                    "两种玩法可同时启用。命中本玩法任一勾选规则就剪辑。")
    intro.pack(side="left", fill="x", expand=True)
    intro.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(1, e.width)))
    # 矮屏先为操作按钮预留空间，剩余高度由可滚动的规则页使用。
    buttons = ttk.Frame(frame)
    buttons.pack(side="bottom", fill="x", pady=(unit // 2, 0))
    style = ttk.Style(window)
    style.configure("Modes.TNotebook.Tab", padding=(2 * gap, gap // 2))
    style.map("Modes.TNotebook.Tab", foreground=[("selected", "#13549A")])
    modes = ttk.Notebook(frame, style="Modes.TNotebook")
    modes.pack(fill="both", expand=True)
    profiles = {mode: _profile(modes, mode, unit, ui) for mode in _MODES}
    saved = False

    def restore():
        mode = list(profiles)[modes.index("current")]
        show, _ = profiles[mode]
        show(DEFAULTS[mode])

    def save():
        nonlocal saved
        try:
            save_settings({mode: read() for mode, (_, read) in profiles.items()})
        except (ValueError, OSError) as exc:
            messagebox.showerror(ui("Could not save settings", "无法保存设置"),
                                 ui(str(exc), getattr(exc, "zh", str(exc))), parent=window)
            return
        saved = True
        window.destroy()

    ui.bind(ttk.Button(buttons, command=restore), "Reset this mode", "恢复当前玩法默认值").pack(side="left")
    ui.bind(ttk.Button(buttons, command=save), "Save both modes", "保存全部设置").pack(side="right")
    ui.bind(ttk.Button(buttons, command=window.destroy), "Cancel", "取消").pack(side="right", padx=gap)
    window.bind("<Escape>", lambda e: window.destroy())
    problem = None
    try:
        settings = load_settings()
    except (ValueError, OSError) as exc:
        problem = ui(str(exc), getattr(exc, "zh", str(exc)))
        settings = DEFAULTS
    for mode, (show, _) in profiles.items():
        show(settings[mode])
    ui.refresh(ui.code)
    _place(window, unit)
    if problem:
        messagebox.showwarning(ui("Could not load settings", "无法读取设置"),
                               problem + "\n" + ui("Defaults loaded. Saving will replace your existing settings.",
                                                   "已载入默认值，保存后才会覆盖原设置。"), parent=window)
    window.wait_window()
    return saved


def edit_settings():
    """只在用户成功保存时返回 True。复用已有 Tk 根窗口，关闭时保留它。"""
    global _dialog
    if _dialog is not None:
        _dialog.lift()
        _dialog.focus_set()
        return False
    root = tk._default_root
    try:
        _dialog = tk.Toplevel(root) if root is not None else tk.Tk()
        _dialog.withdraw()
        if root is not None and root.winfo_viewable():
            _dialog.transient(root)
        return _edit(_dialog)
    except tk.TclError as exc:
        message = "无法打开「超级精彩击杀」设置。" if preferred_language() == "zh" else "Could not open epic shots settings."
        raise RuntimeError(f"{message} {exc}") from exc
    finally:
        if _dialog is not None:
            try:
                _dialog.destroy()
            except tk.TclError:
                pass  # 主窗口已由取消、保存或系统关闭。
            _dialog = None
