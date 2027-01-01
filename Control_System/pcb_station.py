# -*- coding: utf-8 -*-
"""
Станция производства печатных плат: единая программа управления и контроля.

Выберите папку проекта с Gerber-файлами платы (медь верх/низ, контур и карманы, паяльная маска верх/низ,
сверловка). Вкладки:
  • Механообработка — фрезеровка контура и карманов, сверловка (G-code);
  • Фоторезист      — экспонирование слоёв меди (.pm5s для Photon Mono M5s);
  • Маска           — экспонирование слоёв паяльной маски;
  • Расстановщик    — пока заглушка.
Если файлов для операции нет, вкладка серая; при щелчке по ней предлагается выбрать файл.

Запуск:  python pcb_station.py
Рядом должны лежать: pcb_common.py, photo_exposure.py, milling_tab.py, pcb_generator.py, pcb_geometry.py,
а для фоторезиста и маски ещё ref.pm5s и LayerImport.uvtop.
Библиотеки:  pip install pillow resvg-py gerbonara
"""
import os
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from pcb_common import (APP_DIR, ROLE_TITLES, Dispatcher, Project, classify_file, load_app_state,
                        update_app_state)

try:                                   # без pillow / resvg-py недоступны только фоторезист и маска
    import photo_exposure as px
    PHOTO_ERROR = None
except Exception as _e:  # noqa: BLE001
    px = None
    PHOTO_ERROR = f"{type(_e).__name__}: {_e}"

try:                                   # без pcb_generator.py / pcb_geometry.py недоступна механообработка
    from milling_tab import MillingTab
    MILLING_ERROR = None
except Exception as _e:  # noqa: BLE001
    MillingTab = None
    MILLING_ERROR = f"{type(_e).__name__}: {_e}"

TABS = (("mech", "Механообработка"), ("photo", "Фоторезист"), ("mask", "Маска"), ("placer", "Расстановщик"))
REAL_TABS = ("mech", "photo", "mask")


# ---------- небольшие виджеты ----------
class TabStrip(tk.Frame):
    """Строка вкладок: выбранная, обычные и серые (нет файлов — но на них можно щёлкнуть)."""
    SELECTED_BG, NORMAL_BG, OFF_FG = "#ffffff", "#dcdcdc", "#9a9a9a"

    def __init__(self, parent, tabs, on_click):
        super().__init__(parent, bg="#bdbdbd")
        self.labels = {}
        for key, title in tabs:
            lb = tk.Label(self, text=title, padx=22, pady=7, cursor="hand2", bg=self.NORMAL_BG)
            lb.pack(side="left", padx=(0, 1))
            lb.bind("<Button-1>", lambda e, k=key: on_click(k))
            self.labels[key] = lb

    def update_tabs(self, selected, enabled):
        for key, lb in self.labels.items():
            if key == selected:
                lb.configure(bg=self.SELECTED_BG, fg="black", font=("TkDefaultFont", 10, "bold"))
            else:
                lb.configure(bg=self.NORMAL_BG, fg="black" if enabled[key] else self.OFF_FG,
                             font=("TkDefaultFont", 10))


class ChoiceDialog(tk.Toplevel):
    """Выбор одного варианта из списка. show() возвращает значение варианта или None."""

    def __init__(self, parent, title, text, options):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.resizable(False, False)
        self.options, self.result = options, None
        self.var = tk.IntVar(value=0)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=text, wraplength=420, justify="left").pack(anchor="w", pady=(0, 8))
        for i, (_, label) in enumerate(options):
            ttk.Radiobutton(body, text=label, variable=self.var, value=i).pack(anchor="w")
        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=(12, 0))
        ttk.Button(btns, text="OK", command=self._ok).pack(side="right")
        ttk.Button(btns, text="Отмена", command=self.destroy).pack(side="right", padx=(0, 8))
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self.geometry(f"+{parent.winfo_rootx() + 120}+{parent.winfo_rooty() + 120}")
        try:
            self.wait_visibility()
            self.grab_set()
        except tk.TclError:
            pass

    def _ok(self):
        self.result = self.options[self.var.get()][0]
        self.destroy()

    def show(self):
        self.wait_window(self)
        return self.result


class MessageFrame(ttk.Frame):
    """Страница с крупным сообщением: приветствие, заглушка, недоступный модуль."""

    def __init__(self, parent, title, text):
        super().__init__(parent, padding=40)
        ttk.Label(self, text=title, font=("TkDefaultFont", 14, "bold")).pack(anchor="w")
        ttk.Label(self, text=text, wraplength=800, justify="left", foreground="#555555").pack(anchor="w", pady=(10, 0))


# ---------- главное окно ----------
class Station(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Станция производства печатных плат")
        self.geometry("1280x900")
        self.minsize(1100, 760)

        self.project = Project()
        self.dispatcher = Dispatcher(self.log, self._on_busy)
        self.current_key = None
        self.tabs = {}
        self._last_dir = str(Path.home())
        self._build_ui()

        self.bind("<FocusIn>", self._on_focus)
        self.bind_all("<Control-KeyPress>", self._on_ctrl_key)       # Ctrl+S — главное действие вкладки
        self.after(100, self._tick)
        self._refresh_strip()

    # ---------- интерфейс ----------
    def _build_ui(self):
        top = ttk.Frame(self, padding=(10, 8, 10, 4))
        top.pack(fill="x")
        self.btn_folder = ttk.Button(top, text="Папка проекта…", command=self.choose_folder)
        self.btn_folder.pack(side="left")
        self.folder_var = tk.StringVar(value="Папка не выбрана")
        ttk.Label(top, textvariable=self.folder_var).pack(side="left", padx=12)

        bottom = ttk.Frame(self, padding=(10, 0, 10, 8))
        bottom.pack(side="bottom", fill="x")
        self.progress = ttk.Progressbar(bottom, mode="indeterminate")
        self.progress.pack(fill="x", pady=(6, 4))
        log_frame = ttk.Frame(bottom)
        log_frame.pack(fill="x")
        self.log_text = tk.Text(log_frame, height=8, state="disabled", wrap="word")
        sb = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        self.strip = TabStrip(self, TABS, self._on_tab_click)
        self.strip.pack(fill="x", padx=10)
        tk.Frame(self, height=1, bg="#bdbdbd").pack(fill="x", padx=10)

        self.content = ttk.Frame(self)
        self.content.pack(fill="both", expand=True, padx=10, pady=(4, 0))
        self.content.rowconfigure(0, weight=1)
        self.content.columnconfigure(0, weight=1)

        self.welcome = MessageFrame(
            self.content, "Выберите папку проекта",
            "Нажмите «Папка проекта…» и укажите папку с Gerber-файлами платы: медь (верх и низ), контур и карманы, "
            "паяльная маска (верх и низ), сверловка. Программа сама определит назначение файлов.\n\n"
            "Серые вкладки — для них нет файлов. Щёлкните по такой вкладке, чтобы выбрать файл вручную.")
        self.welcome.grid(row=0, column=0, sticky="nsew")

        self.tabs["mech"] = (MillingTab(self.content, self) if MillingTab else
                             MessageFrame(self.content, "Механообработка недоступна", MILLING_ERROR or ""))
        if px:
            self.tabs["photo"] = px.PhotoTab(self.content, self, [("copper_top", "Верх (F.Cu)"),
                                                                  ("copper_bottom", "Низ (B.Cu)")])
            self.tabs["mask"] = px.PhotoTab(self.content, self, [("mask_top", "Верх (F.Mask)"),
                                                                 ("mask_bottom", "Низ (B.Mask)")])
        else:
            for key, title in (("photo", "Фоторезист недоступен"), ("mask", "Маска недоступна")):
                self.tabs[key] = MessageFrame(
                    self.content, title,
                    f"{PHOTO_ERROR}\n\nУстановите библиотеки:  pip install pillow resvg-py gerbonara")
        self.tabs["placer"] = MessageFrame(
            self.content, "Расстановщик", "Модуль в разработке: здесь будет расстановка компонентов.")
        for tab in self.tabs.values():
            tab.grid(row=0, column=0, sticky="nsew")
        self.welcome.tkraise()

    # ---------- общие службы для вкладок ----------
    @property
    def busy(self):
        return self.dispatcher.busy

    @property
    def current_tab(self):
        return self.tabs.get(self.current_key)

    def log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def run_job(self, func, on_done):
        """Фоновая задача (одна за раз). print() из неё идёт в журнал, on_done(результат, ошибка) — в главном потоке."""
        if not self.dispatcher.run(func, on_done):
            messagebox.showinfo("Занято", "Дождитесь окончания текущей операции.", parent=self)
            return False
        return True

    def ask_in_main(self, func):
        """Из рабочего потока: выполнить func() (например, диалог) в главном потоке и вернуть результат."""
        return self.dispatcher.ask(func)

    def _on_busy(self, busy):
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()
        for tab in self.tabs.values():
            if hasattr(tab, "set_busy"):
                tab.set_busy(busy)

    def _tick(self):
        self.after(100, self._tick)          # сначала следующий тик: диалог внутри pump не остановит журнал
        self.dispatcher.pump()

    # ---------- проект и вкладки ----------
    def available(self, key):
        p = self.project
        if key == "mech":
            return MillingTab is not None and (p.has("outline") or p.has("drill"))
        if key == "photo":
            return px is not None and (p.has("copper_top") or p.has("copper_bottom"))
        if key == "mask":
            return px is not None and (p.has("mask_top") or p.has("mask_bottom"))
        return True                                    # расстановщик — заглушка, всегда доступен

    def _refresh_strip(self):
        self.strip.update_tabs(self.current_key, {key: self.available(key) for key, _ in TABS})

    def _ensure_selection(self):
        """Если выбранная вкладка стала недоступной (или ничего не выбрано) — выбрать первую доступную."""
        if self.current_key == "placer":
            return
        if self.current_key in REAL_TABS and self.available(self.current_key):
            return
        first = next((k for k in REAL_TABS if self.available(k)), None)
        self.select(first)

    def select(self, key):
        self.current_key = key
        (self.tabs[key] if key else self.welcome).tkraise()
        self._refresh_strip()
        tab = self.current_tab
        if tab is not None and hasattr(tab, "on_show"):
            tab.on_show()

    def project_changed(self):
        """Набор файлов изменился: обновить вкладки и доступность."""
        self.folder_var.set(str(self.project.folder) if self.project.folder else "Папка не выбрана")
        self._ensure_selection()
        for tab in self.tabs.values():
            if hasattr(tab, "refresh_project"):
                tab.refresh_project()
        self._refresh_strip()

    def choose_folder(self):
        if self.busy:
            return
        folder = filedialog.askdirectory(parent=self, title="Папка проекта (Gerber и сверловка)",
                                         initialdir=self._last_dir, mustexist=True)
        if folder:
            self.open_project(folder)

    def open_project(self, folder):
        try:
            self.project.scan(folder)
        except OSError as e:
            messagebox.showerror("Папка проекта", f"Не удалось прочитать папку:\n{e}", parent=self)
            return
        self._last_dir = str(folder)
        update_app_state(last_folder=str(folder))
        self.log(f"Проект: {folder}")
        for line in self.project.summary():
            self.log(line)
        if len(self.project.files["outline"]) > 1:
            self.log(f"ВНИМАНИЕ: несколько файлов контура, используется {self.project.first('outline').name}")
        self.current_key = None                        # выбрать первую доступную вкладку
        self.project_changed()

    def restore_last_project(self):
        last = load_app_state().get("last_folder")
        if last and Path(last).is_dir():
            self.open_project(last)

    def assign_file(self, path, allowed_roles):
        """Назначает выбранный вручную файл на одну из ролей (спрашивает, если по имени не понять). Возвращает роль."""
        role = classify_file(path)
        if role not in allowed_roles:
            role = ChoiceDialog(self, "Какой это файл?",
                                f"Назначение файла не определено по имени:\n{Path(path).name}\n\nЭто:",
                                [(r, ROLE_TITLES[r]) for r in allowed_roles]).show()
            if role is None:
                return None
        self.project.assign(role, path)
        self._last_dir = str(Path(path).parent)
        self.log(f"Назначен файл: {ROLE_TITLES[role]} — {path}")
        self.project_changed()
        return role

    def _on_tab_click(self, key):
        if self.available(key):
            self.select(key)
        else:
            self._offer_file(key)

    def _offer_file(self, key):
        """Серая вкладка: предложить выбрать файл для этой операции."""
        if key in ("photo", "mask") and px is None:
            messagebox.showerror("Недоступно", f"{PHOTO_ERROR}\n\nУстановите:  pip install pillow resvg-py gerbonara",
                                 parent=self)
            return
        if key == "mech" and MillingTab is None:
            messagebox.showerror("Недоступно", MILLING_ERROR or "", parent=self)
            return
        spec = {
            "mech": ("Выберите файл контура и карманов (Gerber) или сверловки (.drl)",
                     [("Контур и сверловка", "*.gbr *.gm1 *.gko *.gml *.drl *.xln"), ("Все файлы", "*.*")],
                     ["outline", "drill"]),
            "photo": ("Для этой вкладки нет файлов меди. Выберите Gerber слоя меди",
                      [("Gerber", "*.gbr *.gtl *.gbl *.ger"), ("Все файлы", "*.*")], ["copper_top", "copper_bottom"]),
            "mask": ("Для этой вкладки нет файлов маски. Выберите Gerber паяльной маски",
                     [("Gerber", "*.gbr *.gts *.gbs *.ger"), ("Все файлы", "*.*")], ["mask_top", "mask_bottom"]),
        }[key]
        path = filedialog.askopenfilename(parent=self, title=spec[0], initialdir=self._last_dir, filetypes=spec[1])
        if not path:
            return
        if self.assign_file(path, spec[2]) and self.available(key):
            self.select(key)

    # ---------- принтер ----------
    def open_printer_settings(self):
        if px is None or self.busy:
            return
        px.PrinterSettingsDialog(self, px.PRINTER, self._apply_printer_settings)

    def _apply_printer_settings(self, st):
        """Применить настройки принтера, записать в printer_settings.ini и обновить оба предпросмотра."""
        px.apply_printer_settings(st)
        try:
            px.save_printer_settings(st)
            self.log(f"Настройки принтера применены и сохранены: {px.printer_settings_path()}")
        except OSError as e:
            self.log(f"Настройки применены, но файл не записан: {e}")
            messagebox.showwarning("Настройки принтера",
                                   f"Настройки применены, но сохранить файл не удалось:\n{e}", parent=self)
        for tab in self.tabs.values():
            if hasattr(tab, "panel"):
                tab.panel.on_printer_settings_changed()

    # ---------- события ----------
    def _on_focus(self, _event=None):
        tab = self.current_tab
        if tab is not None and hasattr(tab, "check_file_changed"):
            tab.check_file_changed()

    def _on_ctrl_key(self, e):
        """Ctrl+S при любой раскладке (на русской клавише S соответствует «ы», код клавиши 83 в Windows)."""
        if e.keysym.lower() in ("s", "cyrillic_yeru") or (sys.platform == "win32" and e.keycode == 83):
            tab = self.current_tab
            action = getattr(tab, "primary_action", None)
            if action:
                action()
                return "break"


def main():
    os.chdir(APP_DIR)        # относительные пути (temp_img.png, ref.pm5s, LayerImport.uvtop) — от папки программы
    try:                     # чёткий интерфейс на HiDPI-мониторах Windows
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    warnings = []
    if px is not None:       # настройки принтера (printer_settings.ini создаётся при первом запуске)
        settings, warnings = px.load_printer_settings()
        px.apply_printer_settings(settings)
    app = Station()
    for w in warnings:
        app.log(w)
    if PHOTO_ERROR:
        app.log(f"Фоторезист и маска недоступны: {PHOTO_ERROR}")
    if MILLING_ERROR:
        app.log(f"Механообработка недоступна: {MILLING_ERROR}")
    app.restore_last_project()
    app.mainloop()


if __name__ == "__main__":
    main()
