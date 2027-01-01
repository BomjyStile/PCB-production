# -*- coding: utf-8 -*-
"""
Вкладка «Механообработка»: фрезеровка контура и карманов, сверловка.

Расчёт G-code делает pcb_generator.generate_gcode (pcb_geometry.py — рядом). Здесь только окно:
настройки, таблицы фрез и свёрл, диалог выбора инструмента в спорных случаях и запуск расчёта.
Настройки хранятся в pcb_settings.json в папке проекта (тот же файл, что у консольной версии генератора).
"""
import shutil
import tempfile
import tkinter as tk
from dataclasses import asdict
from pathlib import Path
from tkinter import messagebox, ttk

import pcb_generator as gen
from pcb_common import load_app_state, load_json, open_folder, parse_float, save_json, update_app_state

SETTINGS_FILE = "pcb_settings.json"

DEFAULT_MILL = {
    "tools": [{"diameter": 1.0, "feed_per_mm": 100.0}, {"diameter": 2.0, "feed_per_mm": 150.0}],
    "depth": 1.8, "layer": 0.6, "feed": None, "multipass": True, "margin": 0.0,
    "safe_z": 3.0, "spindle": 12000, "travel_feed": 800.0,
    "tabs": 4, "tab_width": 1.5, "clear_pockets": True,
}
DEFAULT_DRILL = {
    "tools": [{"diameter": 0.8, "max_plunge": 100.0, "max_feed": 150.0},
              {"diameter": 1.5, "max_plunge": 80.0, "max_feed": 120.0}],
    "depth": 1.8, "feed": None, "layer": 0.3,
    "safe_z": 3.0, "spindle": 10000, "travel_feed": 800.0,
}
MILL_TOOL_HEADERS = ("Ø фрезы, мм", "Макс. подача при слое 1 мм, мм/мин")
DRILL_TOOL_HEADERS = ("Ø сверла, мм", "Макс. вертикальная подача", "Макс. горизонтальная подача")


# ---------- настройки: словари <-> формы (без tkinter, чтобы проверять отдельно) ----------
def merged(defaults, data):
    """Значения по умолчанию, поверх них — сохранённые (неизвестные ключи отбрасываются)."""
    result = dict(defaults)
    for key, value in (data or {}).items():
        if key in defaults:
            result[key] = value
    return result


def tool_rows(cls, tools):
    """Инструменты (словари или объекты) -> строки таблицы."""
    rows = []
    for t in tools or []:
        d = t if isinstance(t, dict) else asdict(t)
        rows.append([f"{d[name]:g}" for name in cls.__dataclass_fields__ if name in d])
    return rows


def parse_tool_rows(cls, rows, title):
    """Строки таблицы -> (список инструментов, ошибки). Полностью пустые строки пропускаются."""
    tools, errors = [], []
    for i, row in enumerate(rows, 1):
        if not any(str(v).strip() for v in row):
            continue
        values = [parse_float(v) for v in row]
        if len(values) != len(cls.__dataclass_fields__) or any(v is None or v <= 0 for v in values):
            errors.append(f"{title}: строка {i} — все значения должны быть числами больше 0")
            continue
        tools.append(cls(*values))
    if not tools and not errors:
        errors.append(f"{title}: добавьте хотя бы один инструмент")
    return tools, errors


class _Reader:
    """Чтение чисел из формы с накоплением ошибок."""

    def __init__(self, form, prefix):
        self.form, self.prefix, self.errors = form, prefix, []

    def num(self, key, title, optional=False, zero_ok=False, integer=False):
        text = str(self.form.get(key, "")).strip()
        if not text:
            if not optional:
                self.errors.append(f"{self.prefix}: «{title}» — укажите значение")
            return None
        v = parse_float(text)
        if v is None or v < 0 or (v == 0 and not zero_ok):
            self.errors.append(f"{self.prefix}: «{title}» — число {'не меньше' if zero_ok else 'больше'} 0")
            return None
        return int(round(v)) if integer else v


def parse_mill_form(form, tools):
    """Форма фрезеровки -> (MillSettings | None, ошибки). Пустые «Подача» и «Высота слоя» = рассчитать по инструменту."""
    r = _Reader(form, "Фрезеровка")
    multipass = bool(form.get("multipass", True))
    depth = r.num("depth", "Глубина фрезеровки")
    layer = r.num("layer", "Высота слоя", optional=True) if multipass else None
    feed = r.num("feed", "Подача", optional=True)
    spindle = r.num("spindle", "Обороты шпинделя", integer=True)
    safe_z = r.num("safe_z", "Безопасная высота")
    travel = r.num("travel_feed", "Подача холостых перемещений")
    margin = r.num("margin", "Отступ контура (margin)", zero_ok=True)
    tab_width = r.num("tab_width", "Ширина перемычки")
    tabs = r.num("tabs", "Перемычки", zero_ok=True, integer=True)
    if tabs is not None and tabs not in (0, 2, 4):
        r.errors.append("Фрезеровка: число перемычек — 0, 2 или 4")
    if multipass and layer is None and feed is None and not r.errors:
        r.errors.append("Фрезеровка: укажите подачу или высоту слоя (второе рассчитается по фрезе)")
    if r.errors:
        return None, r.errors
    return gen.MillSettings(
        tools=tools, depth=depth, safe_z=safe_z, spindle=spindle, travel_feed=travel,
        feed=feed, layer=layer, multipass=multipass, margin=margin, tabs=tabs, tab_width=tab_width,
        clear_pockets=bool(form.get("clear_pockets", True))), []


def parse_drill_form(form, tools):
    """Форма сверловки -> (DrillSettings | None, ошибки). Пустая «Подача» = максимумы сверла."""
    r = _Reader(form, "Сверловка")
    depth = r.num("depth", "Глубина сверловки")
    feed = r.num("feed", "Подача", optional=True)
    spindle = r.num("spindle", "Обороты шпинделя", integer=True)
    safe_z = r.num("safe_z", "Безопасная высота")
    travel = r.num("travel_feed", "Подача холостых перемещений")
    layer = r.num("layer", "Слой при рассверливании")
    if r.errors:
        return None, r.errors
    return gen.DrillSettings(tools=tools, depth=depth, safe_z=safe_z, spindle=spindle,
                             travel_feed=travel, feed=feed, layer=layer), []


def run_generation(outline, drill_files, mill, drill, out_dir, choose):
    """
    Вызывает generate_gcode. Файлы сверловки копируются во временную папку: так подходят и файлы,
    выбранные вручную из других мест. Контур передаётся явно.
    """
    with tempfile.TemporaryDirectory(prefix="pcb_gen_") as tmp:
        for i, p in enumerate(drill_files):
            shutil.copy2(p, Path(tmp) / f"{i:02d}_{Path(p).name}")
        return gen.generate_gcode(tmp, milling=mill, drilling=drill, outline=outline,
                                  out_dir=out_dir, choose=choose)


# ---------- виджеты ----------
class ToolTable(ttk.Frame):
    """Таблица инструментов: строки полей ввода, кнопки «×» и «+ добавить»."""

    def __init__(self, parent, headers):
        super().__init__(parent)
        self.headers = headers
        self.rows = []                                  # [{"vars": [...], "widgets": [...], "del": Button}]
        for c, text in enumerate(headers):
            ttk.Label(self, text=text, wraplength=130, justify="left").grid(row=0, column=c, sticky="w", padx=(0, 6))
        self.btn_add = ttk.Button(self, text="+ добавить", command=self.add_row)
        self._regrid()

    def add_row(self, values=None):
        vars_ = [tk.StringVar(value=(values[i] if values and i < len(values) else ""))
                 for i in range(len(self.headers))]
        widgets = [ttk.Entry(self, textvariable=v, width=11) for v in vars_]
        row = {"vars": vars_, "widgets": widgets}
        row["del"] = ttk.Button(self, text="×", width=2, command=lambda r=row: self.remove_row(r))
        self.rows.append(row)
        self._regrid()

    def remove_row(self, row):
        for w in row["widgets"] + [row["del"]]:
            w.destroy()
        self.rows.remove(row)
        self._regrid()

    def set_rows(self, rows):
        for row in list(self.rows):
            self.remove_row(row)
        for values in rows:
            self.add_row(values)

    def get_rows(self):
        return [[v.get() for v in row["vars"]] for row in self.rows]

    def _regrid(self):
        for i, row in enumerate(self.rows, 1):
            for c, w in enumerate(row["widgets"]):
                w.grid(row=i, column=c, padx=(0, 6), pady=1)
            row["del"].grid(row=i, column=len(self.headers))
        self.btn_add.grid(row=len(self.rows) + 1, column=0, columnspan=len(self.headers), sticky="w", pady=(4, 0))


class ToolChoiceDialog(tk.Toplevel):
    """
    Спорный случай (нет подходящей фрезы/сверла): пропустить, выбрать из списка или задать другой инструмент.
    show() возвращает инструмент или None (пропустить).
    """

    def __init__(self, parent, problem, tools):
        super().__init__(parent)
        self.title("Выбор инструмента")
        self.transient(parent)
        self.resizable(False, False)
        self.tools = tools
        self.cls = type(tools[0])
        self.result = None
        drill = self.cls is gen.Drill
        headers = DRILL_TOOL_HEADERS if drill else MILL_TOOL_HEADERS

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=problem, wraplength=460, justify="left").pack(anchor="w", pady=(0, 10))

        self.choice = tk.IntVar(value=-1)               # -1 — пропустить, 0..n-1 — из списка, n — другой
        ttk.Radiobutton(body, text="Пропустить", variable=self.choice, value=-1).pack(anchor="w")
        for i, t in enumerate(tools):
            if drill:
                text = f"Ø{t.diameter:g} мм: вертикальная {t.max_plunge:g}, горизонтальная {t.max_feed:g} мм/мин"
            else:
                text = f"Ø{t.diameter:g} мм: подача {t.feed_per_mm:g} мм/мин при слое 1 мм"
            ttk.Radiobutton(body, text=text, variable=self.choice, value=i).pack(anchor="w")

        other = ttk.Frame(body)
        other.pack(anchor="w", pady=(4, 0), fill="x")
        ttk.Radiobutton(other, text="Другой инструмент:", variable=self.choice, value=len(tools)).grid(
            row=0, column=0, columnspan=len(headers), sticky="w")
        self.vars = []
        for c, text in enumerate(headers):
            ttk.Label(other, text=text, wraplength=140, justify="left").grid(row=1, column=c, sticky="w", padx=(18 if c == 0 else 6, 0))
            v = tk.StringVar()
            ttk.Entry(other, textvariable=v, width=11).grid(row=2, column=c, sticky="w", padx=(18 if c == 0 else 6, 0))
            self.vars.append(v)

        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=(12, 0))
        ttk.Button(btns, text="OK", command=self._ok).pack(side="right")
        self.bind("<Return>", lambda e: self._ok())
        self.protocol("WM_DELETE_WINDOW", self._skip)
        self.geometry(f"+{parent.winfo_rootx() + 100}+{parent.winfo_rooty() + 100}")
        try:
            self.wait_visibility()
            self.grab_set()
        except tk.TclError:
            pass

    def _skip(self):
        self.result = None
        self.destroy()

    def _ok(self):
        i = self.choice.get()
        if i == -1:
            self.result = None
        elif i < len(self.tools):
            self.result = self.tools[i]
        else:
            values = [parse_float(v.get()) for v in self.vars]
            if any(v is None or v <= 0 for v in values):
                messagebox.showerror("Выбор инструмента", "Укажите числа больше 0 для всех полей.", parent=self)
                return
            self.result = self.cls(*values)
        self.destroy()

    def show(self):
        self.wait_window(self)
        return self.result


# ---------- вкладка ----------
class MillingTab(ttk.Frame):
    def __init__(self, parent, station):
        super().__init__(parent, padding=10)
        self.station = station
        self.do_mill = tk.BooleanVar(value=True)
        self.do_drill = tk.BooleanVar(value=True)
        self.multipass = tk.BooleanVar(value=True)
        self.clear_pockets = tk.BooleanVar(value=True)
        self.mv = {k: tk.StringVar() for k in ("depth", "layer", "feed", "spindle", "safe_z",
                                               "travel_feed", "margin", "tabs", "tab_width")}
        self.dv = {k: tk.StringVar() for k in ("depth", "feed", "spindle", "safe_z", "travel_feed", "layer")}
        self._settings_folder = None
        self._available = (False, False)
        self._build()

    # ---------- интерфейс ----------
    def _field(self, parent, row, label, var, width=10, hint=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(parent, textvariable=var, width=width)
        entry.grid(row=row, column=1, sticky="w", padx=(8, 0), pady=2)
        if hint:
            ttk.Label(parent, text=hint, foreground="#777777").grid(row=row, column=2, sticky="w", padx=(6, 0))
        return entry

    def _build(self):
        self.columnconfigure(0, weight=1, uniform="cols")
        self.columnconfigure(1, weight=1, uniform="cols")

        info = ttk.LabelFrame(self, text="Файлы проекта", padding=8)
        info.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.info_outline = ttk.Label(info, text="")
        self.info_outline.pack(anchor="w")
        self.info_drill = ttk.Label(info, text="")
        self.info_drill.pack(anchor="w")

        # --- фрезеровка ---
        self.chk_mill = ttk.Checkbutton(self, text="Фрезеровка контура и карманов", variable=self.do_mill)
        mill = ttk.LabelFrame(self, labelwidget=self.chk_mill, padding=8)
        mill.grid(row=1, column=0, sticky="nsew", padx=(0, 6))
        self.mill_tools = ToolTable(mill, MILL_TOOL_HEADERS)
        self.mill_tools.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self._field(mill, 1, "Глубина фрезеровки, мм", self.mv["depth"])
        ttk.Checkbutton(mill, text="Многослойная фрезеровка", variable=self.multipass,
                        command=self._on_multipass).grid(row=2, column=0, columnspan=3, sticky="w")
        self.layer_entry = self._field(mill, 3, "Высота слоя, мм", self.mv["layer"], hint="пусто — по подаче")
        self._field(mill, 4, "Подача, мм/мин", self.mv["feed"], hint="пусто — по высоте слоя")
        self._field(mill, 5, "Обороты шпинделя, об/мин", self.mv["spindle"])
        self._field(mill, 6, "Безопасная высота, мм", self.mv["safe_z"])
        self._field(mill, 7, "Подача холостых перемещений", self.mv["travel_feed"])
        self._field(mill, 8, "Отступ контура (margin), мм", self.mv["margin"])
        ttk.Label(mill, text="Перемычки (0, 2, 4)").grid(row=9, column=0, sticky="w", pady=2)
        ttk.Combobox(mill, textvariable=self.mv["tabs"], values=("0", "2", "4"), width=7, state="readonly").grid(
            row=9, column=1, sticky="w", padx=(8, 0))
        self._field(mill, 10, "Ширина перемычки, мм", self.mv["tab_width"])
        ttk.Checkbutton(mill, text="Выбирать карман целиком", variable=self.clear_pockets).grid(
            row=11, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # --- сверловка ---
        self.chk_drill = ttk.Checkbutton(self, text="Сверловка отверстий", variable=self.do_drill)
        drill = ttk.LabelFrame(self, labelwidget=self.chk_drill, padding=8)
        drill.grid(row=1, column=1, sticky="nsew", padx=(6, 0))
        self.drill_tools = ToolTable(drill, DRILL_TOOL_HEADERS)
        self.drill_tools.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self._field(drill, 1, "Глубина сверловки, мм", self.dv["depth"])
        self._field(drill, 2, "Подача, мм/мин", self.dv["feed"], hint="пусто — максимумы сверла")
        self._field(drill, 3, "Обороты шпинделя, об/мин", self.dv["spindle"])
        self._field(drill, 4, "Безопасная высота, мм", self.dv["safe_z"])
        self._field(drill, 5, "Подача холостых перемещений", self.dv["travel_feed"])
        self._field(drill, 6, "Слой при рассверливании, мм", self.dv["layer"])
        ttk.Label(drill, wraplength=400, justify="left", foreground="#777777",
                  text="Сверло подбирается само: допуск по диаметру ±0.005 мм; отверстие больше любого сверла — "
                       "рассверливание; меньше любого — программа спросит, что делать.").grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(10, 0))

        # --- запуск ---
        bar = ttk.Frame(self)
        bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.btn_generate = ttk.Button(bar, text="Создать G-code  (Ctrl+S)", command=self.generate)
        self.btn_generate.pack(side="left", ipadx=14, ipady=3)
        self.out_label = ttk.Label(bar, text="")
        self.out_label.pack(side="left", padx=12)
        self.btn_open = ttk.Button(bar, text="Открыть папку", command=self._open_out)
        self.btn_open.pack(side="left")

        self.mill_tools.set_rows(tool_rows(gen.Mill, DEFAULT_MILL["tools"]))
        self.drill_tools.set_rows(tool_rows(gen.Drill, DEFAULT_DRILL["tools"]))
        self._fill_mill(DEFAULT_MILL)
        self._fill_drill(DEFAULT_DRILL)

    def _on_multipass(self):
        self.layer_entry.state(["!disabled"] if self.multipass.get() else ["disabled"])

    # ---------- заполнение форм ----------
    @staticmethod
    def _text(v):
        return "" if v is None else (str(v) if isinstance(v, int) else f"{v:g}")

    def _fill_mill(self, data):
        d = merged(DEFAULT_MILL, data)
        self.mill_tools.set_rows(tool_rows(gen.Mill, d["tools"]))
        for key in self.mv:
            self.mv[key].set(self._text(d[key]))
        self.multipass.set(bool(d["multipass"]))
        self.clear_pockets.set(bool(d["clear_pockets"]))
        self._on_multipass()

    def _fill_drill(self, data):
        d = merged(DEFAULT_DRILL, data)
        self.drill_tools.set_rows(tool_rows(gen.Drill, d["tools"]))
        for key in self.dv:
            self.dv[key].set(self._text(d[key]))

    def _mill_form(self):
        form = {k: v.get() for k, v in self.mv.items()}
        form.update(multipass=self.multipass.get(), clear_pockets=self.clear_pockets.get())
        return form

    # ---------- проект ----------
    def refresh_project(self):
        proj = self.station.project
        outline, drills = proj.first("outline"), proj.files["drill"]
        self.info_outline.configure(text="Контур и карманы: " + (outline.name if outline else "нет файла"))
        self.info_drill.configure(text="Сверловка: " + (", ".join(p.name for p in drills) if drills else "нет файлов"))

        had_outline, had_drills = self._available
        self.chk_mill.state(["!disabled"] if outline else ["disabled"])
        self.chk_drill.state(["!disabled"] if drills else ["disabled"])
        if not outline:
            self.do_mill.set(False)
        elif not had_outline:
            self.do_mill.set(True)
        if not drills:
            self.do_drill.set(False)
        elif not had_drills:
            self.do_drill.set(True)
        self._available = (bool(outline), bool(drills))

        if proj.folder:
            self.out_label.configure(text=f"Папка вывода: {proj.folder / 'gcode'}")
            if self._settings_folder != proj.folder:             # настройки — из файла проекта или прежние
                self._settings_folder = proj.folder
                data = load_json(proj.folder / SETTINGS_FILE)
                if not data:
                    data = {k: v for k, v in load_app_state().items() if k in ("milling", "drilling")}
                self._fill_mill(data.get("milling"))
                self._fill_drill(data.get("drilling"))

    def on_show(self):
        pass

    def set_busy(self, busy):
        self.btn_generate.state(["disabled"] if busy else ["!disabled"])

    def primary_action(self):
        self.generate()

    def _open_out(self):
        folder = self.station.project.folder
        if folder:
            out = folder / "gcode"
            try:
                open_folder(out if out.exists() else folder)
            except OSError as e:
                messagebox.showerror("Папка", str(e), parent=self)

    # ---------- расчёт ----------
    def _read_mill(self):
        tools, errors = parse_tool_rows(gen.Mill, self.mill_tools.get_rows(), "Фрезы")
        settings, errs = parse_mill_form(self._mill_form(), tools)
        return settings, errors + errs

    def _read_drill(self):
        tools, errors = parse_tool_rows(gen.Drill, self.drill_tools.get_rows(), "Свёрла")
        settings, errs = parse_drill_form({k: v.get() for k, v in self.dv.items()}, tools)
        return settings, errors + errs

    def _save_settings(self, mill, drill):
        """Сохраняет настройки в папку проекта и как значения по умолчанию для новых проектов."""
        saved = load_json(self.station.project.folder / SETTINGS_FILE)
        if mill:
            saved["milling"] = asdict(mill)
        if drill:
            saved["drilling"] = asdict(drill)
        try:
            save_json(self.station.project.folder / SETTINGS_FILE, saved)
        except OSError as e:
            self.station.log(f"Не удалось записать {SETTINGS_FILE}: {e}")
        update_app_state(**{k: saved[k] for k in ("milling", "drilling") if k in saved})

    def generate(self):
        st = self.station
        if st.busy:
            return
        proj = st.project
        if not (self.do_mill.get() or self.do_drill.get()):
            messagebox.showwarning("Механообработка", "Нет доступных операций: включите фрезеровку или сверловку "
                                   "(нужен файл контура или сверловки).", parent=self)
            return
        errors, mill, drill = [], None, None
        if self.do_mill.get():
            mill, errs = self._read_mill()
            errors += errs
        if self.do_drill.get():
            drill, errs = self._read_drill()
            errors += errs
        if errors:
            messagebox.showerror("Механообработка", "\n".join(errors), parent=self)
            return

        self._save_settings(mill, drill)
        out_dir = proj.folder / "gcode"
        outline = proj.first("outline")
        drill_files = list(proj.files["drill"]) if drill else []
        st.log("Создание G-code…")
        st.run_job(lambda: run_generation(outline, drill_files, mill, drill, out_dir, self._choose), self._on_done)

    def _choose(self, problem, tools):
        """Вызывается из рабочего потока: вопрос пользователю в главном потоке."""
        return self.station.ask_in_main(lambda: ToolChoiceDialog(self.station, problem, tools).show())

    def _on_done(self, result, error):
        if error is not None:
            self.station.log(f"ОШИБКА: {error}")
            messagebox.showerror("Механообработка", str(error), parent=self)
            return
        for line in result.report:
            self.station.log(line)
        for w in result.warnings:
            self.station.log(f"ВНИМАНИЕ: {w}")
        self.station.log("Файлы G-code:")
        for p in result.files:
            self.station.log(f"  {p}")
        text = "Файлов G-code: %d\n%s" % (len(result.files), "\n".join(p.name for p in result.files))
        if result.warnings:
            messagebox.showwarning("G-code создан, есть замечания",
                                   text + "\n\nЗамечания:\n" + "\n".join(result.warnings), parent=self)
        else:
            messagebox.showinfo("G-code создан", text, parent=self)
