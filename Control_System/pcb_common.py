# -*- coding: utf-8 -*-
"""
Общее для модулей программы: пути, файлы проекта (какой файл для какой операции),
фоновые задачи и вопросы пользователю из рабочего потока.

Без tkinter — модуль можно проверять отдельно.
"""
import contextlib
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path

if getattr(sys, "frozen", False):          # на случай сборки в .exe
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent

APP_STATE_FILE = "pcb_station_state.json"  # последняя папка и настройки по умолчанию (рядом с программой)


# ---------- мелочи ----------
def unique_path(path):
    """Если файл существует — добавляет _1, _2… (чтобы не затирать при сохранении по умолчанию)."""
    p = Path(path)
    if not p.exists():
        return p
    i = 1
    while True:
        cand = p.with_name(f"{p.stem}_{i}{p.suffix}")
        if not cand.exists():
            return cand
        i += 1


def parse_float(text):
    """Число из текста (запятая допускается) или None."""
    try:
        return float(str(text).strip().replace(",", "."))
    except ValueError:
        return None


def open_folder(path):
    """Открывает папку в проводнике."""
    path = str(path)
    if os.name == "nt":
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_app_state():
    return load_json(APP_DIR / APP_STATE_FILE)


def update_app_state(**changes):
    """Обновляет отдельные ключи в pcb_station_state.json (ошибки записи не критичны)."""
    state = load_app_state()
    state.update(changes)
    try:
        save_json(APP_DIR / APP_STATE_FILE, state)
    except OSError:
        pass


# ---------- файлы проекта ----------
GERBER_SUFFIXES = (".gbr", ".ger", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gm1", ".gko", ".gml")
DRILL_SUFFIXES = (".drl", ".xln")

ROLES = ("copper_top", "copper_bottom", "outline", "mask_top", "mask_bottom", "drill")
ROLE_TITLES = {
    "copper_top": "Медь, верх (F.Cu)",
    "copper_bottom": "Медь, низ (B.Cu)",
    "outline": "Контур и карманы (Edge.Cuts)",
    "mask_top": "Маска, верх (F.Mask)",
    "mask_bottom": "Маска, низ (B.Mask)",
    "drill": "Отверстия (сверловка)",
}

_BY_SUFFIX = {".gtl": "copper_top", ".gbl": "copper_bottom", ".gts": "mask_top", ".gbs": "mask_bottom",
              ".gko": "outline", ".gm1": "outline", ".gml": "outline"}
_NAME_RULES = (
    ("outline", r"edge[._ -]?cuts|outline|profile"),
    ("copper_top", r"(?<![a-z0-9])(f|top)[._ -]?(cu|copper)(?![a-z])"),
    ("copper_bottom", r"(?<![a-z0-9])(b|bot|bottom)[._ -]?(cu|copper)(?![a-z])"),
    ("mask_top", r"(?<![a-z0-9])(f|top)[._ -]?(mask|solder.?mask)"),
    ("mask_bottom", r"(?<![a-z0-9])(b|bot|bottom)[._ -]?(mask|solder.?mask)"),
)


def classify_file(path):
    """Роль файла по расширению и имени (KiCad: *-F_Cu.gbr, *-Edge_Cuts.gbr, *.drl …) или None."""
    p = Path(path)
    suffix, stem = p.suffix.lower(), p.stem.lower()
    if suffix in DRILL_SUFFIXES:
        return "drill"
    if suffix not in GERBER_SUFFIXES:
        return None
    if suffix in _BY_SUFFIX:
        return _BY_SUFFIX[suffix]
    for role, pattern in _NAME_RULES:
        if re.search(pattern, stem):
            return role
    return None


class Project:
    """Папка с файлами платы: какой файл для какой операции."""

    def __init__(self):
        self.folder = None
        self.files = {role: [] for role in ROLES}

    @property
    def name(self):
        return self.folder.name if self.folder else ""

    def scan(self, folder):
        """Разбирает файлы папки по ролям (подпапки не просматриваются)."""
        folder = Path(folder)
        files = {role: [] for role in ROLES}
        for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
            if p.is_file():
                role = classify_file(p)
                if role:
                    files[role].append(p)
        self.folder, self.files = folder, files

    def first(self, role):
        items = self.files.get(role)
        return items[0] if items else None

    def has(self, role):
        return bool(self.files.get(role))

    def assign(self, role, path):
        """Назначает файл на роль (выбран вручную). Сверловка — добавляется к списку, остальное заменяется."""
        path = Path(path)
        if self.folder is None:
            self.folder = path.parent
        if role == "drill":
            if path not in self.files["drill"]:
                self.files["drill"].append(path)
        else:
            self.files[role] = [path]

    def summary(self):
        """Строки для журнала: что найдено."""
        lines = []
        for role in ROLES:
            items = self.files[role]
            lines.append(f"  {ROLE_TITLES[role]}: " + (", ".join(p.name for p in items) if items else "нет"))
        return lines


# ---------- фоновые задачи ----------
class QueueWriter(io.TextIOBase):
    """Перехватывает print() рабочего потока и отправляет строки в очередь журнала."""

    def __init__(self, q):
        self.q = q
        self._buf = ""

    def write(self, s):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self.q.put(("log", line))
        return len(s)

    def flush(self):
        if self._buf.strip():
            self.q.put(("log", self._buf))
        self._buf = ""


class Dispatcher:
    """
    Фоновые задачи и вопросы пользователю из рабочего потока.
    Рабочий поток только кладёт сообщения в очередь; pump() вызывается из главного потока
    (по таймеру) и выполняет их — так диалоги и обновление окна идут в главном потоке.
    """

    def __init__(self, log, on_busy=None):
        self.q = queue.Queue()
        self.log = log                 # log(text) — вывод в журнал (главный поток)
        self.on_busy = on_busy or (lambda busy: None)
        self.busy = False
        self._callbacks = {}
        self._next_id = 0

    def run(self, func, on_done):
        """
        Запускает func() в потоке; print() из неё идёт в журнал. По окончании в главном потоке
        вызывается on_done(результат, исключение). Возвращает False, если другая задача ещё идёт.
        """
        if self.busy:
            return False
        self._next_id += 1
        job = self._next_id
        self._callbacks[job] = on_done
        self.busy = True
        self.on_busy(True)

        def runner():
            writer = QueueWriter(self.q)
            try:
                with contextlib.redirect_stdout(writer):
                    value = func()
                writer.flush()
                self.q.put(("job", job, value, None))
            except Exception as e:  # noqa: BLE001
                writer.flush()
                self.q.put(("job", job, None, e))

        threading.Thread(target=runner, daemon=True).start()
        return True

    def ask(self, func):
        """Из рабочего потока: выполнить func() в главном потоке (например, диалог) и дождаться результата."""
        done, box = threading.Event(), {}
        self.q.put(("ask", func, box, done))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def pump(self):
        """Разбирает очередь (вызывать из главного потока)."""
        items = []
        try:
            while True:
                items.append(self.q.get_nowait())
        except queue.Empty:
            pass
        for kind, *data in items:
            if kind == "log":
                self.log(data[0])
            elif kind == "ask":
                func, box, done = data
                try:
                    box["value"] = func()
                except BaseException as e:  # noqa: BLE001
                    box["error"] = e
                finally:
                    done.set()
            elif kind == "job":
                job, value, error = data
                self.busy = False
                self.on_busy(False)
                callback = self._callbacks.pop(job, None)
                if callback:
                    try:
                        callback(value, error)
                    except Exception as e:  # noqa: BLE001
                        self.log(f"ОШИБКА в обработчике завершения: {e}")
