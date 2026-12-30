# -*- coding: utf-8 -*-
"""
KiCad SVG / Gerber (.gbr) -> .pm5s (Anycubic Photon Mono M5s) — оконная версия.

Две функции ниже (convert_kicad_svg_to_perfect_12k_png и replace_layer_via_uvtop)
взяты из исходного проекта main_1.py БЕЗ изменения логики. Отличия помечены «# GUI:».
Всё остальное — только окно, которое вызывает эти функции.

Gerber: pip install gerbonara. Слой переводится в SVG (мм) и идёт тем же путём, что SVG из KiCad;
рядом ищется файл контура платы (*-Edge_Cuts.gbr), по нему задаются границы платы.

Настройки принтера (экран в мм и пикселях, сдвиг начала координат, время между засветами) — кнопка
«Настройки принтера…», хранятся в printer_settings.ini рядом с программой (можно править вручную).
Исходная функция конвертации читает размеры экрана и сдвиг из этих настроек (места помечены # GUI:).

Предпросмотр повёрнут на 180° (на итоговую картинку не влияет): начало координат — в правом нижнем углу,
X растёт влево, Y — вверх; начало — угол платы без сдвига, запас шкалы в минус — 5 мм.
Сохранение: кнопка или Ctrl+S. «Засветка, с» — выдержка, записывается в .pm5s через UVtools.

Коррекция положения (справа от предпросмотра): сдвиг (мм или пиксели), поворот вокруг центра платы
и эквидистанта границ засветки. Применяется и к итоговому файлу; без коррекции работают исходные функции.

Предпросмотр встроен в главное окно: колесо мыши — масштаб, перетаскивание — перемещение,
двойной щелчок — вписать; обновляется сам при смене файла и переключателей.

Промежуточный PNG сохраняется как temp_img.png в папке программы (как и в исходнике)
и перезаписывается при каждом сохранении. Файлы ref.pm5s и LayerImport.uvtop
должны лежать там же.
"""
import configparser
import contextlib
import io
import math
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageTk
import resvg_py


# ==========================================================
# ИСХОДНЫЙ ПРОЕКТ (логика не менялась)
# ==========================================================
def convert_kicad_svg_to_perfect_12k_png(input_svg_path, output_png_path, corner="top_left", invert_mask=False,
                                         mirror_horizontal=True):
    """
    Конвертирует SVG печатной платы из KiCad в эталонный растр PNG под матрицу Anycubic Photon Mono M5s.

    :param input_svg_path: Путь к исходному файлу SVG из KiCad.
    :param output_png_path: Путь для сохранения готового 12K PNG.
    :param corner: В какой угол дисплея прижать плату ("top_left", "bottom_left", "top_right", "bottom_right").
    :param invert_mask: False -> ПОЗИТИВ (белые дороги на черном), True -> НЕГАТИВ (черные дороги на белом).
    :param mirror_horizontal: True -> Отзеркалить плату слева направо (критично для нижнего слоя B.Cu).
    """
    # ==========================================================
    # ШАГ 1: Аппаратные константы Photon Mono M5s
    # ==========================================================
    MATRIX_W = PV_MATRIX_W  # GUI: разрешение экрана по X — из настроек принтера (было 11520)
    MATRIX_H = PV_MATRIX_H  # GUI: разрешение экрана по Y — из настроек (было 5120)

    SCREEN_W_MM = PV_SCREEN_W_MM  # GUI: физическая ширина экрана в мм — из настроек (было 218.88)
    SCREEN_H_MM = PV_SCREEN_H_MM  # GUI: физическая высота экрана в мм — из настроек (было 122.88)

    MM_PER_INCH = 25.4

    # Расчет точной плотности пикселей (DPI) принтера по осям
    PRINTER_DPI_X = (MATRIX_W / SCREEN_W_MM) * MM_PER_INCH  # ~1337.03 DPI
    PRINTER_DPI_Y = (MATRIX_H / SCREEN_H_MM) * MM_PER_INCH  # ~1058.47 DPI

    # ==========================================================
    # ШАГ 2: Извлечение размеров платы и защита краев от обрезки
    # ==========================================================
    tree = ET.parse(input_svg_path)
    root = tree.getroot()

    # Удаляем возможную внутреннюю обрезку по контуру (clip-path), если KiCad её добавил
    for elem in root.iter():
        if 'clip-path' in elem.attrib:
            del elem.attrib['clip-path']

    viewbox_str = root.get('viewBox') or root.get('viewbox')
    if not viewbox_str:
        raise ValueError("В SVG файле отсутствует атрибут viewBox. Проверьте экспорт KiCad.")

    vb_parts = [float(x) for x in viewbox_str.split()]
    if len(vb_parts) != 4:
        raise ValueError(f"Неверный формат viewBox: {viewbox_str}")

    orig_w_mm = vb_parts[2]
    orig_h_mm = vb_parts[3]
    print(f"Физические размеры платы из KiCad: {orig_w_mm:.2f} x {orig_h_mm:.2f} мм")

    # Добавляем виртуальное поле вокруг viewBox, чтобы крайние дорожки не обрезались,
    # а затем полностью компенсируем его при вставке на матрицу (смещение = 0)
    PAD_MM = 0.5
    vb_x = vb_parts[0] - PAD_MM
    vb_y = vb_parts[1] - PAD_MM
    padded_w_mm = orig_w_mm + (PAD_MM * 2)
    padded_h_mm = orig_h_mm + (PAD_MM * 2)

    root.set('viewBox', f"{vb_x} {vb_y} {padded_w_mm} {padded_h_mm}")

    # ==========================================================
    # ШАГ 3: Точный расчет пикселей растра (с учетом пикселя 19:24)
    # ==========================================================
    # Считаем реальные габариты платы в пикселях матрицы
    orig_pcb_w_px = int(round((orig_w_mm / MM_PER_INCH) * PRINTER_DPI_X))
    orig_pcb_h_px = int(round((orig_h_mm / MM_PER_INCH) * PRINTER_DPI_Y))

    if orig_pcb_w_px > MATRIX_W or orig_pcb_h_px > MATRIX_H:
        print("ВНИМАНИЕ: Физические размеры платы превышают область печати принтера!")

    # Размер виртуального поля в пикселях для точной компенсации при вставке
    pad_px_x = int(round((PAD_MM / MM_PER_INCH) * PRINTER_DPI_X))
    pad_px_y = int(round((PAD_MM / MM_PER_INCH) * PRINTER_DPI_Y))

    final_padded_w = orig_pcb_w_px + (pad_px_x * 2)
    final_padded_h = orig_pcb_h_px + (pad_px_y * 2)

    # Рендерим с 4x суперсэмплингом без дробного округления zoom_factor
    OVERSAMPLE = 4
    root.set('width', str(final_padded_w * OVERSAMPLE))
    root.set('height', str(final_padded_h * OVERSAMPLE))
    root.set('preserveAspectRatio', 'none')
    modified_svg_string = ET.tostring(root, encoding='utf-8').decode('utf-8')

    # ==========================================================
    # ШАГ 4: Рендеринг и пиксельная бинаризация (Позитив / Негатив)
    # ==========================================================
    png_bytes = resvg_py.svg_to_bytes(svg_string=modified_svg_string)

    Image.MAX_IMAGE_PIXELS = None

    # Накладываем на чистый белый фон, чтобы проявить скрытые слои KiCad
    raw_img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    pcb_canvas = Image.new("RGBA", raw_img.size, "WHITE")
    pcb_canvas.paste(raw_img, (0, 0), raw_img)

    # Сжимаем с 4x суперсэмплинга в точный размер матрицы (уже с учетом пропорций 19:24)
    pcb_canvas = pcb_canvas.resize((final_padded_w, final_padded_h), Image.Resampling.BILINEAR)

    # Переводим в градации серого для фильтрации
    grayscale_pcb = pcb_canvas.convert("L")

    # Бинаризация по порогу яркости 128 (сохраняет точную толщину всех дорожек)
    if not invert_mask:
        # ПОЗИТИВ: Дорожки KiCad (темные пиксели) делаем БЕЛЫМИ (255) для засветки
        binary_pcb = Image.eval(grayscale_pcb, lambda pixel: 0 if pixel > 128 else 255)
    else:
        # НЕГАТИВ: Дорожки KiCad делаем ЧЕРНЫМИ (0), а текстолит платы вокруг БЕЛЫМ (255)
        binary_pcb = Image.eval(grayscale_pcb, lambda pixel: 255 if pixel > 128 else 0)

    # Автоматическое отзеркаливание (необходимо для нижнего слоя B.Cu)
    if mirror_horizontal:
        print("Применение автоматического зеркалирования (слева направо)...")
        binary_pcb = ImageOps.mirror(binary_pcb)

    # ==========================================================
    # ШАГ 5: Сборка кадра 12K с компенсацией поля (нулевое смещение)
    # ==========================================================
    final_frame = Image.new("RGB", (MATRIX_W, MATRIX_H), color="black")

    SAFE_PADDING = 2

    # Вычисляем координаты самой платы, а затем вычитаем pad_px_x / pad_px_y,
    # чтобы плата встала ровно на своё калибровочное место
    if corner == "top_left":
        paste_x = SAFE_PADDING + int(round((PV_TOP_LEFT_MM[0] / MM_PER_INCH) * PRINTER_DPI_X)) - pad_px_x  # GUI: было 1.1
        paste_y = SAFE_PADDING + int(round((PV_TOP_LEFT_MM[1] / MM_PER_INCH) * PRINTER_DPI_Y)) - pad_px_y  # GUI: было 0.575
    elif corner == "bottom_left":
        paste_x = SAFE_PADDING - pad_px_x
        paste_y = MATRIX_H - orig_pcb_h_px - SAFE_PADDING - pad_px_y
    elif corner == "top_right":
        paste_x = MATRIX_W - orig_pcb_w_px - SAFE_PADDING - pad_px_x
        paste_y = SAFE_PADDING - pad_px_y
    elif corner == "bottom_right":
        paste_x = MATRIX_W - orig_pcb_w_px - SAFE_PADDING - pad_px_x
        paste_y = MATRIX_H - orig_pcb_h_px - SAFE_PADDING - pad_px_y
    else:
        raise ValueError(f"Неизвестный угол: {corner}")

    # Вклеиваем подготовленный рисунок платы с учетом компенсации
    final_frame.paste(binary_pcb, (paste_x, paste_y))

    # ==========================================================
    # ШАГ 6: Сохранение финального файла
    # ==========================================================
    output_dir = os.path.dirname(output_png_path)
    if output_dir and not os.path.exists(output_dir):
        os.makedirs(output_dir, exist_ok=True)

    final_frame.save(output_png_path, "PNG")

    print("==================================================")
    print(f"Размер платы на матрице принтера: {orig_pcb_w_px} x {orig_pcb_h_px} px")
    print(f"Общий размер холста 12K: {MATRIX_W} x {MATRIX_H} px")
    print(f"Положение самой платы на экране: {corner} (X: {paste_x + pad_px_x}, Y: {paste_y + pad_px_y})")
    # GUI: сообщение «ЭТАЛОННЫЙ PNG УСПЕШНО СФОРМИРОВАН» убрано
    print("==================================================")



def replace_layer_via_uvtop(
        output_pm5s,
        TARGET_PNG="temp_img.png",
        INPUT_PM5S="ref.pm5s",
        UVTOOLS_CMD_PATH=r"C:\Program Files\UVtools\UVtoolsCmd.exe",
        TEMPLATE_UVTOP="LayerImport.uvtop",
        TARGET_LAYER=0):
    # 1. Проверяем наличие шаблона
    if not os.path.exists(TEMPLATE_UVTOP):
        print(f"Ошибка: Не найден файл шаблона {TEMPLATE_UVTOP}")
        return False  # GUI: возвращаем признак результата (раньше было просто return)

    # 2. Читаем шаблон и заменяем плейсхолдеры на реальные данные
    with open(TEMPLATE_UVTOP, "r", encoding="utf-8") as file:
        template_content = file.read()

    # Экранируем путь для корректного чтения утилитой (особенно актуально для Windows)
    escaped_png_path = TARGET_PNG.replace("\\", "\\\\")

    modified_content = template_content.format(
        IMAGE_PATH=escaped_png_path, LAYER_NUMBER=str(TARGET_LAYER)
    )

    # 3. Создаем временный .uvtop файл, чтобы не мусорить на диске
    with tempfile.NamedTemporaryFile(
        mode="w", delete=False, suffix=".uvtop", encoding="utf-8"
    ) as temp_uvtop:
        temp_uvtop.write(modified_content)
        temp_uvtop_path = temp_uvtop.name

    try:
        # Для безопасности сначала копируем исходный файл в выходной,
        # так как UVtoolsCmd перезаписывает переданный ему файл на месте.
        if os.path.exists(output_pm5s):
            os.remove(output_pm5s)
        import shutil

        shutil.copyfile(INPUT_PM5S, output_pm5s)

        # 4. Формируем команду для UVtoolsCmd
        # Синтаксис: UVtoolsCmd run <файл_нарезки> <файл_операции>
        command = [UVTOOLS_CMD_PATH, "run", output_pm5s, temp_uvtop_path]

        print(
            f"Запуск операции... Заменяем слой {TARGET_LAYER} в файле {output_pm5s}"
        )

        # 5. Выполняем консольную команду
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)  # GUI: чтобы в exe не мигало чёрное окно
        )

        # GUI: показываем обычный вывод UVtools (помогает искать причину «белого прямоугольника»)
        if result.stdout and result.stdout.strip():
            print("Вывод UVtoolsCmd:")
            print(result.stdout.strip())

        if result.returncode == 0:
            print("Успешно! Слой успешно заменен в файле .pm5s.")
            return True  # GUI
        else:
            print("Произошла ошибка при выполнении UVtoolsCmd:")
            print(result.stderr)
            return False  # GUI

    finally:
        # Удаляем временный файл макроса после завершения процесса
        if os.path.exists(temp_uvtop_path):
            os.remove(temp_uvtop_path)


# ==========================================================
# GERBER (новый код; исходные функции не затрагивает)
# ==========================================================
# Идея: Gerber -> SVG в миллиметрах (библиотека gerbonara) -> та же функция
# convert_kicad_svg_to_perfect_12k_png. Так размер, разрешение 19:24, поля, отступы
# и калибровка угла полностью совпадают с работой для SVG из KiCad.
# Нужна библиотека:  pip install gerbonara
GERBER_EXTS = (".gbr", ".gtl", ".gbl", ".gm1", ".gko", ".gml")
OUTLINE_EXTS = (".gm1", ".gko", ".gml")


def is_gerber(path):
    """Файл считается Gerber, если расширение не .svg и входит в список Gerber-расширений."""
    return Path(path).suffix.lower() in GERBER_EXTS


def _looks_like_outline(p):
    """Похож ли файл на контур платы (Edge.Cuts): KiCad — '*-Edge_Cuts.gbr', другие САПР — .gm1/.gko/.gml."""
    p = Path(p)
    suffix, low = p.suffix.lower(), p.name.lower()
    if suffix in OUTLINE_EXTS:
        return True
    if suffix == ".gbr":
        return ("edge" in low and "cuts" in low) or "outline" in low or "profile" in low
    return False


def find_gerber_outline(gbr_path):
    """
    Ищет рядом с выбранным слоем файл контура платы (Edge.Cuts). Границы по контуру
    одинаковы для всех слоёв платы, поэтому верх и низ ложатся на экран принтера в одно место —
    так же, как у SVG из KiCad («по границам платы»). Возвращает путь или None.
    """
    p = Path(gbr_path).resolve()
    if _looks_like_outline(p):
        return None                       # выбран сам контур — границы по нему
    try:
        files = [f for f in p.parent.iterdir() if f.is_file() and _looks_like_outline(f)]
    except OSError:
        return None
    if not files:
        return None
    # KiCad: 'проект-B_Cu.gbr' и 'проект-Edge_Cuts.gbr' — одинаковый префикс до последнего '-'
    prefix = (p.stem.rsplit("-", 1)[0] if "-" in p.stem else p.stem).lower()
    same = sorted(f for f in files if f.stem.lower().startswith(prefix))
    if same:
        return same[0]
    return files[0] if len(files) == 1 else None


def gerber_to_svg_file(gbr_path, svg_out_path, outline_path=None):
    """
    Gerber -> SVG (единицы — мм, чёрное на белом) через gerbonara.
    Если указан контур платы, границы SVG берутся по нему. Возвращает короткое примечание об источнике границ.
    """
    try:
        from gerbonara import GerberFile
        from gerbonara.utils import MM
    except ImportError as e:
        raise RuntimeError("Для чтения Gerber нужна библиотека gerbonara.\n"
                           "Установите её командой:  pip install gerbonara") from e

    layer = GerberFile.open(str(gbr_path))

    force_bounds = None
    note = "границы по самому слою"
    if outline_path:
        outline = GerberFile.open(str(outline_path))
        bb = outline.bounding_box(MM)
        if bb:
            force_bounds = bb
            note = f"границы по контуру: {Path(outline_path).name}"

    kwargs = dict(margin=0, arg_unit=MM, svg_unit=MM, force_bounds=force_bounds, fg="black", bg="white")
    try:
        svg_tag = layer.to_svg(**kwargs)
    except TypeError:                       # другая версия gerbonara: цвета по умолчанию тоже чёрный на белом
        kwargs.pop("fg")
        kwargs.pop("bg")
        svg_tag = layer.to_svg(**kwargs)
    svg_text = str(svg_tag)

    # Проверка единиц: размер viewBox должен совпадать с width в мм (иначе размер платы будет неверным)
    head = svg_text[:4000]
    m_vb = re.search(r'viewBox="([^"]+)"', head)
    m_w = re.search(r'\swidth="([0-9.eE+-]+)\s*mm"', head)
    if m_vb and m_w:
        vb_w = float(m_vb.group(1).replace(",", " ").split()[2])
        w_mm = float(m_w.group(1))
        if abs(vb_w - w_mm) > 1e-3 * max(1.0, w_mm):
            raise RuntimeError(f"Неожиданные единицы в SVG из Gerber: viewBox {vb_w} при ширине {w_mm} мм")

    with open(svg_out_path, "w", encoding="utf-8") as f:
        f.write(svg_text)
    return note


def _gerber_to_temp_svg(gbr_path, tmp_dir, outline_path=None, auto_outline=True):
    """Gerber -> временный SVG (мм) в tmp_dir; границы платы — по контуру Edge.Cuts, если он найден."""
    if outline_path is None and auto_outline:
        outline_path = find_gerber_outline(gbr_path)

    if outline_path:
        print(f"Gerber: границы платы заданы контуром {Path(outline_path).name}")
    elif _looks_like_outline(gbr_path):
        print("Gerber: выбран сам контур платы — границы по нему")
    else:
        print("ВНИМАНИЕ: файл контура платы (Edge.Cuts) рядом не найден — границы взяты по самому слою. "
              "У верхнего и нижнего слоёв положение на экране может не совпасть.")

    svg_path = os.path.join(tmp_dir, "layer.svg")
    gerber_to_svg_file(gbr_path, svg_path, outline_path)
    return svg_path


def convert_gerber_to_perfect_12k_png(input_gbr_path, output_png_path, corner="top_left", invert_mask=False,
                                      mirror_horizontal=True, outline_gbr_path=None, auto_outline=True):
    """
    Конвертирует Gerber-слой (.gbr) в эталонный растр PNG 11520x5120 под Anycubic Photon Mono M5s.
    Параметры те же, что у convert_kicad_svg_to_perfect_12k_png (позитив/негатив, зеркало, угол).

    :param input_gbr_path: Gerber-файл слоя (например, B_Cu).
    :param outline_gbr_path: Gerber контура платы (Edge.Cuts) — задаёт границы платы. Если не указан
                             и auto_outline=True, ищется рядом по имени.
    """
    with tempfile.TemporaryDirectory(prefix="gbr2svg_") as tmp:
        svg_path = _gerber_to_temp_svg(input_gbr_path, tmp, outline_gbr_path, auto_outline)
        print("Gerber преобразован в SVG, дальше — как для SVG из KiCad")
        convert_kicad_svg_to_perfect_12k_png(
            input_svg_path=svg_path,
            output_png_path=output_png_path,
            corner=corner,
            invert_mask=invert_mask,
            mirror_horizontal=mirror_horizontal,
        )


# ==========================================================
# ВЫДЕРЖКА (новый код; исходные функции не затрагивает)
# ==========================================================
# Продолжительность засветки записывается в готовый .pm5s командой UVtoolsCmd set-properties.
# Если у вашей версии UVtools другие имена свойств или синтаксис — поправьте константы ниже
# (справка:  UVtoolsCmd set-properties --help,  UVtoolsCmd print-properties файл.pm5s).
UVTOOLS_CMD_PATH = r"C:\Program Files\UVtools\UVtoolsCmd.exe"
EXPOSURE_PROPERTIES = ("BottomExposureTime", "ExposureTime")     # нижние слои и обычные слои


def set_exposure_time(pm5s_path, seconds):
    """Записывает выдержку (секунды) в .pm5s через UVtools. Возвращает True при успехе."""
    value = f"{seconds:g}"
    attempts = [
        # свойство=значение
        [UVTOOLS_CMD_PATH, "set-properties", pm5s_path] + [f"{p}={value}" for p in EXPOSURE_PROPERTIES],
        # пары «свойство значение»
        [UVTOOLS_CMD_PATH, "set-properties", pm5s_path] + [x for p in EXPOSURE_PROPERTIES for x in (p, value)],
    ]
    last_error = ""
    for command in attempts:
        print(f"Запуск UVtools: выдержка {value} с…")
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.stdout and result.stdout.strip():
            print(result.stdout.strip())
        if result.returncode == 0:
            print(f"Выдержка установлена: {value} с")
            return True
        last_error = (result.stderr or "").strip() or (result.stdout or "").strip() or "нет вывода"
    print("Не удалось установить выдержку через UVtools:")
    print(last_error)
    return False


# ==========================================================
# ПРЕДПРОСМОТР И КОРРЕКЦИЯ ПОЛОЖЕНИЯ (отдельный код; исходные функции не затрагивает)
# ==========================================================
# ---------- параметры принтера ----------
# Значения по умолчанию — Anycubic Photon Mono M5s. Меняются в окне «Настройки принтера…» (или вручную
# в файле printer_settings.ini рядом с программой); apply_printer_settings пересчитывает всё производное.
PV_MM_PER_INCH = 25.4
PV_PAD_MM = 0.5
PV_SAFE_PADDING = 2
PV_NEG_MARGIN_MM = 5.0             # запас шкалы в отрицательную сторону (за началом координат)

PRINTER_SETTINGS_FILE = "printer_settings.ini"
PRINTER_DEFAULTS = {
    "screen_width_mm": 218.88,      # размер экрана, мм
    "screen_height_mm": 122.88,
    "screen_width_px": 11520,       # разрешение экрана, пиксели
    "screen_height_px": 5120,
    "origin_offset_x_mm": 1.1,      # сдвиг начала координат (бывший PV_TOP_LEFT_MM), мм
    "origin_offset_y_mm": 0.575,
    "exposure_interval_s": 0.0,     # время между засветами, с (пока не используется)
}
PRINTER = dict(PRINTER_DEFAULTS)    # текущие настройки


def apply_printer_settings(st):
    """Применяет настройки: пересчитывает размеры пикселя, начало координат и область предпросмотра."""
    global PRINTER, PV_MATRIX_W, PV_MATRIX_H, PV_SCREEN_W_MM, PV_SCREEN_H_MM, PV_TOP_LEFT_MM
    global PV_EXPOSURE_INTERVAL_S, PV_DPI_X, PV_DPI_Y, PV_PX_PER_MM_X, PV_PX_PER_MM_Y
    global PV_ORIGIN_MM, PV_WORLD_W_MM, PV_WORLD_H_MM

    PRINTER = dict(st)
    PV_MATRIX_W = int(st["screen_width_px"])
    PV_MATRIX_H = int(st["screen_height_px"])
    PV_SCREEN_W_MM = float(st["screen_width_mm"])
    PV_SCREEN_H_MM = float(st["screen_height_mm"])
    PV_TOP_LEFT_MM = (float(st["origin_offset_x_mm"]), float(st["origin_offset_y_mm"]))   # смещение для corner="top_left"
    PV_EXPOSURE_INTERVAL_S = float(st["exposure_interval_s"])                              # заглушка на будущее

    PV_DPI_X = (PV_MATRIX_W / PV_SCREEN_W_MM) * PV_MM_PER_INCH
    PV_DPI_Y = (PV_MATRIX_H / PV_SCREEN_H_MM) * PV_MM_PER_INCH
    PV_PX_PER_MM_X = PV_MATRIX_W / PV_SCREEN_W_MM      # для M5s: пиксель 19 мкм по X
    PV_PX_PER_MM_Y = PV_MATRIX_H / PV_SCREEN_H_MM      # и 24 мкм по Y

    # Начало координат предпросмотра — там, где при нулевой коррекции окажется угол платы
    # (SAFE_PADDING + сдвиг из настроек, те же формулы, что в исходнике). Координаты: X влево, Y вверх.
    PV_ORIGIN_MM = ((PV_SAFE_PADDING + int(round((PV_TOP_LEFT_MM[0] / PV_MM_PER_INCH) * PV_DPI_X))) / PV_PX_PER_MM_X,
                    (PV_SAFE_PADDING + int(round((PV_TOP_LEFT_MM[1] / PV_MM_PER_INCH) * PV_DPI_Y))) / PV_PX_PER_MM_Y)
    # Область, которую показывает предпросмотр (в мм экрана): от «начало − 5 мм» до дальних краёв экрана
    PV_WORLD_W_MM = PV_SCREEN_W_MM - (PV_ORIGIN_MM[0] - PV_NEG_MARGIN_MM)
    PV_WORLD_H_MM = PV_SCREEN_H_MM - (PV_ORIGIN_MM[1] - PV_NEG_MARGIN_MM)


apply_printer_settings(PRINTER_DEFAULTS)

# проверка значений: ключ -> (название, тип, минимум, максимум)
PRINTER_SPEC = {
    "screen_width_mm": ("Ширина экрана, мм", "float", 1.0, 2000.0),
    "screen_height_mm": ("Высота экрана, мм", "float", 1.0, 2000.0),
    "screen_width_px": ("Ширина экрана, пиксели", "int", 1, 100000),
    "screen_height_px": ("Высота экрана, пиксели", "int", 1, 100000),
    "origin_offset_x_mm": ("Сдвиг начала координат по X, мм", "float", -50.0, 50.0),
    "origin_offset_y_mm": ("Сдвиг начала координат по Y, мм", "float", -50.0, 50.0),
    "exposure_interval_s": ("Время между засветами, с", "float", 0.0, 86400.0),
}

PRINTER_FILE_TEMPLATE = """# Настройки принтера (по умолчанию — Anycubic Photon Mono M5s).
# Файл можно править вручную: программа читает его при запуске, а окно
# «Настройки принтера…» записывает сюда изменения. Десятичный разделитель — точка (запятая тоже допускается).

[printer]
# Размер экрана, мм
screen_width_mm = {screen_width_mm}
screen_height_mm = {screen_height_mm}

# Разрешение экрана, пиксели
screen_width_px = {screen_width_px}
screen_height_px = {screen_height_px}

# Сдвиг начала координат от правого нижнего угла предпросмотра
# (он же левый верхний угол экрана принтера), мм. Определяет, куда на экране ложится плата.
origin_offset_x_mm = {origin_offset_x_mm}
origin_offset_y_mm = {origin_offset_y_mm}

# Время между засветами, с (пока не используется)
exposure_interval_s = {exposure_interval_s}
"""


def check_printer_value(key, value):
    """Проверяет одно значение. Возвращает (значение, None) или (None, текст ошибки)."""
    title, kind, lo, hi = PRINTER_SPEC[key]
    try:
        v = float(str(value).strip().replace(",", "."))
        if kind == "int":
            if abs(v - round(v)) > 1e-9:
                raise ValueError
            v = int(round(v))
    except ValueError:
        return None, f"{title}: нужно {'целое число' if kind == 'int' else 'число'}"
    if not (lo <= v <= hi):
        return None, f"{title}: допустимо от {lo:g} до {hi:g}"
    return v, None


def validate_printer_values(raw):
    """raw — словарь ключ -> текст/число (например, из формы). Возвращает (настройки, список ошибок)."""
    st, errors = {}, []
    for key in PRINTER_SPEC:
        v, err = check_printer_value(key, raw.get(key, ""))
        if err:
            errors.append(err)
        else:
            st[key] = v
    return st, errors


def printer_settings_path():
    return APP_DIR / PRINTER_SETTINGS_FILE


def save_printer_settings(st, path=None):
    """Записывает настройки в текстовый файл с комментариями."""
    def num(v):
        return str(v) if isinstance(v, int) else (f"{v:.6f}".rstrip("0").rstrip(".") or "0")
    text = PRINTER_FILE_TEMPLATE.format(**{k: num(st[k]) for k in PRINTER_DEFAULTS})
    with open(path or printer_settings_path(), "w", encoding="utf-8") as f:
        f.write(text)


def load_printer_settings():
    """
    Читает printer_settings.ini. Если файла нет — создаёт его со значениями по умолчанию.
    Некорректные или отсутствующие параметры заменяются значениями по умолчанию.
    Возвращает (настройки, список предупреждений).
    """
    path = printer_settings_path()
    warnings = []
    if not path.exists():
        try:
            save_printer_settings(PRINTER_DEFAULTS, path)
            warnings.append(f"Создан файл настроек принтера: {path}")
        except OSError as e:
            warnings.append(f"Не удалось создать {PRINTER_SETTINGS_FILE}: {e}")
        return dict(PRINTER_DEFAULTS), warnings

    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    try:
        cp.read(path, encoding="utf-8-sig")
    except (configparser.Error, OSError, UnicodeDecodeError) as e:
        warnings.append(f"{PRINTER_SETTINGS_FILE}: не удалось прочитать ({e}) — настройки по умолчанию")
        return dict(PRINTER_DEFAULTS), warnings

    raw = dict(cp["printer"]) if cp.has_section("printer") else {}
    st = dict(PRINTER_DEFAULTS)
    for key in PRINTER_DEFAULTS:
        if key not in raw:
            warnings.append(f"{PRINTER_SETTINGS_FILE}: нет параметра {key} — значение по умолчанию")
            continue
        v, err = check_printer_value(key, raw[key])
        if err:
            warnings.append(f"{PRINTER_SETTINGS_FILE}: {err} — значение по умолчанию")
        else:
            st[key] = v
    return st, warnings


def board_geometry(w_mm, h_mm):
    """Положение платы на экране (угол платы = начало координат) и её размер в пикселях матрицы."""
    return {"bx": PV_ORIGIN_MM[0], "by": PV_ORIGIN_MM[1],
            "pcb_w_px": int(round((w_mm / PV_MM_PER_INCH) * PV_DPI_X)),
            "pcb_h_px": int(round((h_mm / PV_MM_PER_INCH) * PV_DPI_Y))}

PREVIEW_SCALE = 0.25               # масштаб «базового» кадра относительно 11520x5120
PREVIEW_OVERSAMPLE = 2             # суперсэмплинг при рендере предпросмотра
PV_CRISP_OVERSAMPLE = 2            # суперсэмплинг чёткой картинки при увеличении
PV_CRISP_MIN_K = 8.0               # выше этого масштаба (px холста на 1 мм) картинку перерисовываем чётко
PV_K_MAX = 100.0                   # максимальный масштаб (px холста на 1 мм)
PV_ZOOM_STEP = 1.2                 # шаг масштабирования колесом/кнопками
PV_MAX_HI_PIXELS = 80_000_000      # потолок размера суперсэмплированного рендера (защита памяти)
PV_OFFSET_LIMIT_MM = 1.0           # предел эквидистанты, мм

Image.MAX_IMAGE_PIXELS = None


def _render_light(svg_string):
    """Рендер SVG -> маска L: 255 = фон платы, 0 = дорожки KiCad (порог 128, как в исходнике)."""
    png_bytes = resvg_py.svg_to_bytes(svg_string=svg_string)
    raw_img = Image.open(io.BytesIO(png_bytes))
    raw_img.load()
    del png_bytes
    if raw_img.mode != "RGBA":
        raw_img = raw_img.convert("RGBA")
    canvas = Image.new("RGB", raw_img.size, "WHITE")        # белый фон под прозрачные слои
    canvas.paste(raw_img, (0, 0), raw_img)
    del raw_img
    return canvas.convert("L").point(lambda p: 255 if p > 128 else 0)


def build_preview_base(svg_path):
    """
    Читает SVG (как исходная функция: без clip-path, размеры платы из viewBox) и готовит шаблон
    для рендера: содержимое оборачивается в группу с матрицей @@TF@@, а viewBox/width/height
    подставляются при каждом рендере. Сам рендер здесь не выполняется.
    """
    tree = ET.parse(svg_path)
    root = tree.getroot()

    for elem in root.iter():
        if 'clip-path' in elem.attrib:
            del elem.attrib['clip-path']

    viewbox_str = root.get('viewBox') or root.get('viewbox')
    if not viewbox_str:
        raise ValueError("В SVG файле отсутствует атрибут viewBox. Проверьте экспорт KiCad.")
    vb = [float(x) for x in viewbox_str.split()]
    if len(vb) != 4:
        raise ValueError(f"Неверный формат viewBox: {viewbox_str}")
    w_mm, h_mm = vb[2], vb[3]

    # Всё содержимое — в одну группу, к которой применяются зеркало, поворот и сдвиг
    svg_ns = root.tag[:root.tag.index('}') + 1] if root.tag.startswith('{') else ''
    group = ET.Element(svg_ns + 'g', {'transform': '@@TF@@'})
    for child in list(root):
        root.remove(child)
        group.append(child)
    root.append(group)

    root.set('viewBox', "@@VB@@")
    root.set('width', "@@W@@")
    root.set('height', "@@H@@")
    root.set('preserveAspectRatio', 'none')
    template = ET.tostring(root, encoding='utf-8').decode('utf-8')

    # Положение платы на экране для corner="top_left" — те же формулы, что в исходнике
    return {
        "template": template, "vb0": vb[0], "vb1": vb[1],
        "w_mm": w_mm, "h_mm": h_mm,
        **board_geometry(w_mm, h_mm),
    }


# ---------- геометрия: зеркало, поворот, сдвиг ----------
def _mat_mul(A, B):
    """Композиция аффинных преобразований (a, b, c, d, e, f): сначала B, потом A."""
    return (A[0] * B[0] + A[2] * B[1], A[1] * B[0] + A[3] * B[1],
            A[0] * B[2] + A[2] * B[3], A[1] * B[2] + A[3] * B[3],
            A[0] * B[4] + A[2] * B[5] + A[4], A[1] * B[4] + A[3] * B[5] + A[5])


def _mat_apply(M, x, y):
    return (M[0] * x + M[2] * y + M[4], M[1] * x + M[3] * y + M[5])


def adjust_transforms(data, mirror, angle_deg, dx, dy):
    """
    Возвращает (M, T):
      M — SVG-координаты -> экран принтера (мм), с учётом зеркала, поворота и сдвига;
      T — то же для точек, уже лежащих на экране (контур платы).
    Порядок как в исходнике: плата ставится на калибровочное место, зеркалится, затем
    поворачивается вокруг центра платы (угол > 0 — против часовой стрелки) и сдвигается.
    Ось X вправо, ось Y вниз.
    """
    bx, by, w, h = data["bx"], data["by"], data["w_mm"], data["h_mm"]
    cx, cy = bx + w / 2.0, by + h / 2.0
    base = (1.0, 0.0, 0.0, 1.0, bx - data["vb0"], by - data["vb1"])
    mir = (-1.0, 0.0, 0.0, 1.0, 2.0 * cx, 0.0) if mirror else (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    rot = (ca, -sa, sa, ca, cx - cx * ca - cy * sa, cy + cx * sa - cy * ca)
    shift = (1.0, 0.0, 0.0, 1.0, dx, dy)
    T = _mat_mul(shift, _mat_mul(rot, mir))
    return _mat_mul(T, base), T


def board_polygon_mm(data, T, pad=0.0):
    """Контур платы (с полем pad) на экране принтера после преобразования T, мм."""
    bx, by, w, h = data["bx"], data["by"], data["w_mm"], data["h_mm"]
    corners = [(bx - pad, by - pad), (bx + w + pad, by - pad),
               (bx + w + pad, by + h + pad), (bx - pad, by + h + pad)]
    return [_mat_apply(T, x, y) for x, y in corners]


def adjustments_are_identity(adj):
    return all(abs(adj[k]) < 1e-9 for k in ("dx", "dy", "angle", "offset"))


# ---------- эквидистанта (расширение / сужение белого) ----------
def _grow(img, rx, ry):
    """
    Расширение белых областей на эллипс rx x ry пикселей (в физических единицах это круг,
    т.к. пиксель матрицы не квадратный). Только Pillow: объединение сдвигов по строкам эллипса.
    """
    if rx <= 0 and ry <= 0:
        return img
    W, H = img.size
    px, py = rx + 1, ry + 1
    base = Image.new("L", (W + 2 * px, H + 2 * py), 0)
    base.paste(img, (px, py))

    by_w = {}                                   # ширина горизонтального расширения -> список dy
    for dy in range(0, ry + 1):
        t = 1.0 - (dy / ry) ** 2 if ry > 0 else 1.0
        w = int(math.floor(rx * math.sqrt(max(0.0, t)) + 1e-9))
        by_w.setdefault(w, []).append(dy)

    result = Image.new("L", base.size, 0)
    row = base                                  # горизонтальное расширение на w пикселей
    for w in range(0, rx + 1):
        if w > 0:
            row = ImageChops.lighter(
                row, ImageChops.lighter(ImageChops.offset(base, w, 0), ImageChops.offset(base, -w, 0)))
        for dy in by_w.get(w, ()):
            result = ImageChops.lighter(result, ImageChops.offset(row, 0, dy))
            if dy:
                result = ImageChops.lighter(result, ImageChops.offset(row, 0, -dy))
    return result.crop((px, py, px + W, py + H))


def _shrink(img, rx, ry):
    """Сужение белых областей = расширение чёрных."""
    return ImageChops.invert(_grow(ImageChops.invert(img), rx, ry))


def choose_oversample(W, H):
    for o in (4, 3, 2):
        if W * H * o * o <= PV_MAX_HI_PIXELS:
            return o
    return 1


# ---------- рендер ----------
def render_region(data, params, vx0, vy0, W, H, kx, ky, over, binarize=False):
    """
    Рендерит прямоугольник экрана принтера: левый верхний угол (vx0, vy0) мм, размер W x H пикселей
    при масштабе kx, ky пикселей на мм. Сразу учитываются инверсия, зеркало, сдвиг, поворот
    и эквидистанта. Растр платы вне её контура (плата + поле 0.5 мм) — чёрный, как кадр в исходнике.
    Возвращает L-изображение W x H (бинарное, если binarize=True).
    """
    invert, mirror, dx, dy, angle, off = params

    # поле вокруг области, чтобы эквидистанта не искажалась на краях
    mx = int(math.ceil(abs(off) * kx)) + 1 if off else 0
    my = int(math.ceil(abs(off) * ky)) + 1 if off else 0
    Wm, Hm = W + 2 * mx, H + 2 * my
    ox, oy = vx0 - mx / kx, vy0 - my / ky

    M, T = adjust_transforms(data, mirror, angle, dx, dy)
    matrix = "matrix(" + " ".join(f"{v:.9g}" for v in M) + ")"
    svg_string = (data["template"]
                  .replace("@@VB@@", f"{ox} {oy} {Wm / kx} {Hm / ky}")
                  .replace("@@W@@", str(Wm * over))
                  .replace("@@H@@", str(Hm * over))
                  .replace("@@TF@@", matrix))

    light = _render_light(svg_string)                       # 255 = фон, 0 = дорожки
    hi_size = (Wm * over, Hm * over)
    if light.size != hi_size:
        light = light.resize(hi_size, Image.Resampling.NEAREST)

    # Область растра платы (плата + поле) после поворота и сдвига
    mask = Image.new("L", hi_size, 0)
    pts = [((X - ox) * kx * over, (Y - oy) * ky * over) for X, Y in board_polygon_mm(data, T, PV_PAD_MM)]
    ImageDraw.Draw(mask).polygon(pts, fill=255)

    pol = light if invert else ImageOps.invert(light)       # ПОЗИТИВ: дорожки белые; НЕГАТИВ: дорожки чёрные
    img = ImageChops.darker(pol, mask)
    del light, pol, mask

    if off:
        rx = int(round(abs(off) * kx * over))
        ry = int(round(abs(off) * ky * over))
        img = _grow(img, rx, ry) if off > 0 else _shrink(img, rx, ry)

    if over > 1:
        img = img.resize((Wm, Hm), Image.Resampling.BOX)
    if binarize:
        img = img.point(lambda p: 255 if p >= 128 else 0)
    if mx or my:
        img = img.crop((mx, my, mx + W, my + H))
    return img


def render_board_frame(data, params, kx, ky, over=None, binarize=False):
    """
    Растр платы в сетке пикселей экрана при масштабе kx, ky. Возвращает (изображение, X0, Y0)
    или None, если плата целиком за пределами экрана.
    """
    invert, mirror, dx, dy, angle, off = params
    _, T = adjust_transforms(data, mirror, angle, dx, dy)
    pts = board_polygon_mm(data, T, PV_PAD_MM)
    margin = abs(off) + 1.0 / min(kx, ky)

    fw = int(round(PV_SCREEN_W_MM * kx))
    fh = int(round(PV_SCREEN_H_MM * ky))
    X0 = max(0, int(math.floor((min(p[0] for p in pts) - margin) * kx)))
    Y0 = max(0, int(math.floor((min(p[1] for p in pts) - margin) * ky)))
    X1 = min(fw, int(math.ceil((max(p[0] for p in pts) + margin) * kx)))
    Y1 = min(fh, int(math.ceil((max(p[1] for p in pts) + margin) * ky)))
    if X1 <= X0 or Y1 <= Y0:
        return None
    W, H = X1 - X0, Y1 - Y0
    if over is None:
        over = choose_oversample(W, H)
    img = render_region(data, params, X0 / kx, Y0 / ky, W, H, kx, ky, over, binarize)
    return img, X0, Y0


def render_adjusted_png(source_path, output_png_path, invert_mask, mirror_horizontal, adj):
    """
    Итоговый 12K PNG с коррекцией (сдвиг, поворот, эквидистанта). Используется, когда коррекция
    не нулевая; без неё работают исходные функции. Тот же рендер, что и в предпросмотре.
    """
    with tempfile.TemporaryDirectory(prefix="adj_") as tmp:
        svg_path = source_path
        if is_gerber(source_path):
            svg_path = _gerber_to_temp_svg(source_path, tmp)
        data = build_preview_base(svg_path)

        print(f"Физические размеры платы: {data['w_mm']:.2f} x {data['h_mm']:.2f} мм")
        if data["pcb_w_px"] > PV_MATRIX_W or data["pcb_h_px"] > PV_MATRIX_H:
            print("ВНИМАНИЕ: Физические размеры платы превышают область печати принтера!")

        params = (bool(invert_mask), bool(mirror_horizontal),
                  adj["dx"], adj["dy"], adj["angle"], adj["offset"])
        print("Рендеринг кадра с коррекцией…")
        res = render_board_frame(data, params, PV_PX_PER_MM_X, PV_PX_PER_MM_Y, over=None, binarize=True)

        frame = Image.new("RGB", (PV_MATRIX_W, PV_MATRIX_H), color="black")
        if res is None:
            print("ВНИМАНИЕ: после сдвига плата целиком вне экрана принтера!")
        else:
            img, X0, Y0 = res
            frame.paste(img, (X0, Y0))
            print(f"Область платы в кадре: X {X0}…{X0 + img.width}, Y {Y0}…{Y0 + img.height} px")
        frame.save(output_png_path, "PNG")
    print("==================================================")


class PreviewPanel(ttk.Frame):
    """
    Встроенный предпросмотр кадра принтера: физические пропорции экрана, линейки в мм,
    начало координат (0, 0), масштабирование колесом мыши, перемещение перетаскиванием.
    Справа — коррекция положения: сдвиг, поворот вокруг центра платы, эквидистанта границ.
    """

    ML, MT, MR, MB = 16, 16, 58, 40     # поля холста: линейки снизу (X) и справа (Y)
    BG = "#2b2b2b"
    FG = "#d0d0d0"
    ORIGIN = "#ff4d4d"
    BOARD_BOX = "#4aa3ff"

    def __init__(self, parent, invert_var, mirror_var):
        super().__init__(parent)
        self.invert_var = invert_var
        self.mirror_var = mirror_var

        self.source = None              # SVG или Gerber
        self.data = None
        self.message = "Выберите SVG или Gerber файл"
        self._frame_img = None           # базовый кадр (быстрый)
        self._tkimg = None
        self._q = queue.Queue()
        self._tmp = tempfile.TemporaryDirectory(prefix="pcb_preview_")   # SVG, полученные из Gerber

        self._base_token = 0
        self._base_cache = None          # (путь, mtime, данные)
        self._pending_base = None
        self._frame_token = 0
        self._frame_job = None

        self._crisp = None               # (ключ вида, чёткая картинка)
        self._crisp_pending = None
        self._crisp_token = 0
        self._idle_job = None
        self._redraw_job = None

        self._fit = True
        self.k = 0.0                     # px холста на 1 мм
        self.ox = float(self.ML)         # координаты холста точки (0, 0) мм
        self.oy = float(self.MT)
        self._drag = None
        self._view_key = None
        self._view_region = None
        self._view_params = None

        # коррекция положения: сдвиг и эквидистанта — в мм, поворот — в градусах
        self.adj = {"dx": 0.0, "dy": 0.0, "angle": 0.0, "offset": 0.0}
        self.unit = tk.StringVar(value="мм")
        self._step_shift = tk.StringVar(value="0.1")
        self._step_angle = tk.StringVar(value="0.1")
        self._step_offset = tk.StringVar(value="0.005")
        self._vars = {k: tk.StringVar() for k in self.adj}
        self._titles = {}

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        left = ttk.Frame(self)
        left.grid(row=0, column=0, sticky="nsew")
        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="n", padx=(10, 0))
        self._build_view(left)
        self._build_adjust(right)
        self._sync_entries()

        self.after(50, self._poll)

    # ---------- интерфейс ----------
    def _build_view(self, parent):
        tools = ttk.Frame(parent)
        tools.pack(fill="x", pady=(0, 4))
        ttk.Button(tools, text="−", width=3, command=lambda: self.zoom_step(1 / PV_ZOOM_STEP)).pack(side="left")
        ttk.Button(tools, text="+", width=3, command=lambda: self.zoom_step(PV_ZOOM_STEP)).pack(side="left", padx=(4, 0))
        ttk.Button(tools, text="Вписать", command=self.fit).pack(side="left", padx=(8, 0))
        self.zoom_lbl = ttk.Label(tools, text="")
        self.zoom_lbl.pack(side="left", padx=10)
        ttk.Label(tools, text="колесо — масштаб · перетаскивание — перемещение · двойной щелчок — вписать",
                  foreground="#777777").pack(side="right")

        bottom = ttk.Frame(parent)
        bottom.pack(side="bottom", fill="x", pady=(4, 0))
        self.cursor_lbl = ttk.Label(bottom, text="")
        self.cursor_lbl.pack(side="left")
        self.info = ttk.Label(bottom, text="")
        self.info.pack(side="right")

        self.canvas = tk.Canvas(parent, bg=self.BG, highlightthickness=0, height=300)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._schedule_redraw())
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", lambda e: self.cursor_lbl.configure(text=""))
        self.canvas.bind("<MouseWheel>", self._on_wheel)       # Windows / macOS
        self.canvas.bind("<Button-4>", self._on_wheel)         # Linux
        self.canvas.bind("<Button-5>", self._on_wheel)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", lambda e: self.fit())

    def _build_adjust(self, parent):
        box = ttk.LabelFrame(parent, text="Коррекция положения", padding=8)
        box.pack(fill="x")

        ttk.Label(box, text="Единицы сдвига:").grid(row=0, column=0, columnspan=3, sticky="w")
        cb = ttk.Combobox(box, textvariable=self.unit, values=("мм", "пиксели"), state="readonly", width=9)
        cb.grid(row=0, column=3, columnspan=2, sticky="e")
        cb.bind("<<ComboboxSelected>>", self._on_unit_changed)

        self._row(box, 1, "dx", "", self._step_shift)
        self._row(box, 3, "dy", "", self._step_shift)
        self._row(box, 5, "angle", "Поворот вокруг центра, ° (+ против часовой)", self._step_angle)
        self._row(box, 7, "offset", "Эквидистанта границы, мм", self._step_offset)

        ttk.Button(box, text="Сбросить всё", command=self.reset_adjust).grid(
            row=9, column=0, columnspan=5, sticky="ew", pady=(10, 0))
        ttk.Label(box, wraplength=300, foreground="#777777", justify="left",
                  text="Оси как на шкале: X влево, Y вверх, начало — угол платы без сдвига. Эквидистанта действует на белые (засвечиваемые) области: "
                       "«+» расширяет их, «−» сужает. Изменения применяются и к сохраняемому файлу."
                  ).grid(row=10, column=0, columnspan=5, sticky="w", pady=(8, 0))
        self._update_titles()

    def _row(self, box, r, name, title, step_var):
        lbl = ttk.Label(box, text=title)
        lbl.grid(row=r, column=0, columnspan=5, sticky="w", pady=(8, 0))
        self._titles[name] = lbl
        entry = ttk.Entry(box, textvariable=self._vars[name], width=10)
        entry.grid(row=r + 1, column=0, sticky="w")
        ttk.Button(box, text="−", width=3, command=lambda: self._nudge(name, -1)).grid(row=r + 1, column=1, padx=(4, 0))
        ttk.Button(box, text="+", width=3, command=lambda: self._nudge(name, +1)).grid(row=r + 1, column=2, padx=(2, 0))
        ttk.Label(box, text="шаг").grid(row=r + 1, column=3, padx=(10, 2))
        ttk.Entry(box, textvariable=step_var, width=7).grid(row=r + 1, column=4)
        entry.bind("<Return>", lambda e: self._on_entry(name))
        entry.bind("<FocusOut>", lambda e: self._on_entry(name))

    def _px_mode(self):
        return self.unit.get() == "пиксели"

    def _update_titles(self):
        u = "пикс." if self._px_mode() else "мм"
        self._titles["dx"].configure(text=f"Сдвиг по X (влево), {u}")
        self._titles["dy"].configure(text=f"Сдвиг по Y (вверх), {u}")

    @staticmethod
    def _fmt(v, digits):
        s = f"{v:.{digits}f}".rstrip("0").rstrip(".")
        return "0" if s in ("", "-0") else s

    @staticmethod
    def _parse(text):
        try:
            return float(text.strip().replace(",", "."))
        except ValueError:
            return None

    def _sync_entries(self):
        px = self._px_mode()
        self._vars["dx"].set(self._fmt(self.adj["dx"] * PV_PX_PER_MM_X, 2) if px else self._fmt(self.adj["dx"], 4))
        self._vars["dy"].set(self._fmt(self.adj["dy"] * PV_PX_PER_MM_Y, 2) if px else self._fmt(self.adj["dy"], 4))
        self._vars["angle"].set(self._fmt(self.adj["angle"], 3))
        self._vars["offset"].set(self._fmt(self.adj["offset"], 4))
        self._shown = {k: v.get() for k, v in self._vars.items()}     # что сейчас показано в полях

    def _on_unit_changed(self, _event=None):
        self._step_shift.set("1" if self._px_mode() else "0.1")     # шаг по умолчанию для выбранных единиц
        self._update_titles()
        self._sync_entries()

    def _set_adj(self, name, value):
        if name == "angle":
            value = math.fmod(round(value, 9), 360.0)      # 360° и -360° -> 0, 450° -> 90°
            if abs(value) < 1e-9:
                value = 0.0
        else:
            limits = {"dx": PV_SCREEN_W_MM, "dy": PV_SCREEN_H_MM, "offset": PV_OFFSET_LIMIT_MM}
            value = max(-limits[name], min(limits[name], value))
        changed = abs(value - self.adj[name]) > 1e-9
        self.adj[name] = value
        self._sync_entries()
        if changed:
            self.refresh()

    def commit_entries(self):
        """Применить значения, которые введены в поля, но ещё не подтверждены (например, перед Ctrl+S)."""
        for name in self.adj:
            self._on_entry(name)

    def _on_entry(self, name):
        text = self._vars[name].get()
        if text.strip() == getattr(self, "_shown", {}).get(name):
            return                                   # значение не менялось
        v = self._parse(text)
        if v is None:
            self._sync_entries()
            return
        if name == "dx" and self._px_mode():
            v = v / PV_PX_PER_MM_X
        elif name == "dy" and self._px_mode():
            v = v / PV_PX_PER_MM_Y
        self._set_adj(name, v)

    def _nudge(self, name, sign):
        step_var = {"dx": self._step_shift, "dy": self._step_shift,
                    "angle": self._step_angle, "offset": self._step_offset}[name]
        step = self._parse(step_var.get())
        if step is None or step <= 0:
            return
        if name in ("dx", "dy") and self._px_mode():
            step = step / (PV_PX_PER_MM_X if name == "dx" else PV_PX_PER_MM_Y)
        self._set_adj(name, self.adj[name] + sign * step)

    def reset_adjust(self):
        for k in self.adj:
            self.adj[k] = 0.0
        self._sync_entries()
        self.refresh()

    def get_adjust(self):
        """Текущая коррекция (сдвиг и эквидистанта — мм, поворот — градусы) для сохранения файла."""
        return dict(self.adj)

    def _params(self):
        a = self.adj
        return (bool(self.invert_var.get()), bool(self.mirror_var.get()),
                round(a["dx"], 6), round(a["dy"], 6), round(a["angle"], 6), round(a["offset"], 6))

    # ---------- загрузка и обновление ----------
    def set_source(self, path):
        """Выбран другой файл (или None) — предпросмотр обновляется автоматически."""
        self.source = path or None
        self._fit = True
        if not self.source:
            self.data = None
            self._frame_img = None
            self.message = "Выберите SVG или Gerber файл"
            self.info.configure(text="")
            self._schedule_redraw()
            return
        self._load()

    def check_file_changed(self):
        """Файл переэкспортирован из KiCad — перечитываем (вызывается при возврате фокуса в окно)."""
        if not self.source:
            return
        try:
            mtime = os.path.getmtime(self.source)
        except OSError:
            return
        c = self._base_cache
        if c and c[0] == self.source and c[1] != mtime:
            self._load()

    def _load(self):
        path = self.source
        try:
            mtime = os.path.getmtime(path)
        except OSError as e:
            self.set_error(str(e))
            return
        c = self._base_cache
        if c and c[0] == path and c[1] == mtime:
            self._apply_data(c[2])
            return
        if self._pending_base == (path, mtime):
            return
        self._pending_base = (path, mtime)
        self.data = None
        self._frame_img = None
        self.message = "Загрузка…"
        self.info.configure(text="")
        self._schedule_redraw()
        self._base_token += 1
        threading.Thread(target=self._base_worker, args=(self._base_token, path, mtime),
                         daemon=True).start()

    def _base_worker(self, token, path, mtime):
        try:
            if is_gerber(path):
                # Gerber -> SVG (мм) -> тот же предпросмотр, что и для SVG из KiCad
                tmp_svg = os.path.join(self._tmp.name, f"preview_{token}.svg")
                note = gerber_to_svg_file(path, tmp_svg, find_gerber_outline(path))
                try:
                    data = build_preview_base(tmp_svg)
                finally:
                    try:
                        os.remove(tmp_svg)
                    except OSError:
                        pass
                data["note"] = note
            else:
                data = build_preview_base(path)
            self._q.put(("base", token, path, mtime, data))
        except Exception as e:  # noqa: BLE001
            self._q.put(("base_error", token, f"{type(e).__name__}: {e}"))

    def set_error(self, text):
        self.data = None
        self._frame_img = None
        self.message = "Не удалось построить предпросмотр:\n" + text
        self.info.configure(text="")
        self._schedule_redraw()

    def _apply_data(self, data):
        self.data = data
        self._crisp = None
        self._crisp_pending = None
        self._crisp_token += 1           # результаты чёткого рендера для старых данных отбрасываем
        self._frame_img = None
        self.message = "Построение предпросмотра…"
        self._update_info()
        self._request_frame()
        self._schedule_redraw()

    def on_printer_settings_changed(self):
        """Изменились настройки принтера (экран, начало координат) — пересчитать геометрию и кадр."""
        if self.data is not None:
            self.data.update(board_geometry(self.data["w_mm"], self.data["h_mm"]))
        self._crisp = None
        self._crisp_pending = None
        self._crisp_token += 1
        self._fit = True
        self._frame_img = None
        self.message = "Построение предпросмотра…"
        self._update_info()
        if self.data is not None:
            self._request_frame()
        self._schedule_redraw()

    def refresh(self):
        """Параметры изменились (инверсия, зеркало, сдвиг, поворот, эквидистанта) — пересчитать кадр."""
        if self.data is None:
            return
        self._update_info()
        self._schedule_frame()
        self._schedule_redraw()

    def _update_info(self):
        d = self.data
        if d is None:
            self.info.configure(text="")
            return
        text = (f"Плата {d['w_mm']:.2f} × {d['h_mm']:.2f} мм · центр: "
                f"X {d['w_mm'] / 2 + self.adj['dx']:.2f}, Y {d['h_mm'] / 2 + self.adj['dy']:.2f} мм")
        if d.get("note"):
            text += f" · {d['note']}"
        if d["pcb_w_px"] > PV_MATRIX_W or d["pcb_h_px"] > PV_MATRIX_H:
            text += " · ⚠ плата не помещается в область печати"
        self.info.configure(text=text)

    # ---------- базовый кадр (вся область экрана, уменьшенный) ----------
    def _schedule_frame(self):
        if self._frame_job is not None:
            self.after_cancel(self._frame_job)
        self._frame_job = self.after(60, self._request_frame)

    def _request_frame(self):
        self._frame_job = None
        if self.data is None:
            return
        self._frame_token += 1
        threading.Thread(target=self._frame_worker,
                         args=(self._frame_token, self.data, self._params()), daemon=True).start()

    def _frame_worker(self, token, data, params):
        try:
            kx, ky = PV_PX_PER_MM_X * PREVIEW_SCALE, PV_PX_PER_MM_Y * PREVIEW_SCALE
            frame = Image.new("L", (int(round(PV_SCREEN_W_MM * kx)), int(round(PV_SCREEN_H_MM * ky))), 0)
            res = render_board_frame(data, params, kx, ky, over=PREVIEW_OVERSAMPLE, binarize=False)
            if res is not None:
                frame.paste(res[0], (res[1], res[2]))
            self._q.put(("frame", token, frame))
        except Exception as e:  # noqa: BLE001
            self._q.put(("frame_error", token, f"{type(e).__name__}: {e}"))

    def _poll(self):
        try:
            while True:
                kind, *d = self._q.get_nowait()
                if kind == "base":
                    token, path, mtime, data = d
                    if token == self._base_token:
                        self._pending_base = None
                        self._base_cache = (path, mtime, data)
                        if path == self.source:
                            self._apply_data(data)
                elif kind == "base_error":
                    token, text = d
                    if token == self._base_token:
                        self._pending_base = None
                        self.set_error(text)
                elif kind == "frame":
                    token, frame = d
                    if token == self._frame_token:
                        self._frame_img = frame
                        self._schedule_redraw()
                elif kind == "frame_error":
                    token, text = d
                    if token == self._frame_token:
                        self.set_error(text)
                elif kind == "crisp":
                    token, key, img = d
                    if token == self._crisp_token:
                        self._crisp = (key, img)
                        self._schedule_redraw()
        except queue.Empty:
            pass
        try:
            self.after(50, self._poll)
        except tk.TclError:
            pass

    # ---------- масштаб и перемещение ----------
    def _viewport(self):
        c = self.canvas
        avail_w = c.winfo_width() - self.ML - self.MR
        avail_h = c.winfo_height() - self.MT - self.MB
        k_fit = min(avail_w / PV_WORLD_W_MM, avail_h / PV_WORLD_H_MM) if avail_w > 0 and avail_h > 0 else 0.0
        return avail_w, avail_h, k_fit

    def _clamp_offsets(self, ox, oy, k, avail_w, avail_h):
        sw, sh = PV_WORLD_W_MM * k, PV_WORLD_H_MM * k
        if sw <= avail_w:
            ox = float(self.ML + avail_w - sw)
        else:
            ox = min(float(self.ML), max(self.ML + avail_w - sw, ox))
        if sh <= avail_h:
            oy = float(self.MT + avail_h - sh)
        else:
            oy = min(float(self.MT), max(self.MT + avail_h - sh, oy))
        return ox, oy

    def fit(self):
        self._fit = True
        self._schedule_redraw()

    def zoom_step(self, factor):
        avail_w, avail_h, _ = self._viewport()
        self._zoom_at(factor, self.ML + avail_w / 2, self.MT + avail_h / 2)

    def _zoom_at(self, factor, cx, cy):
        avail_w, avail_h, k_fit = self._viewport()
        if k_fit <= 0 or self.k <= 0:
            return
        new_k = min(max(self.k * factor, k_fit), PV_K_MAX)
        mx = (cx - self.ox) / self.k          # точка экрана (мм) под курсором остаётся на месте
        my = (cy - self.oy) / self.k
        self.ox = cx - mx * new_k
        self.oy = cy - my * new_k
        self.k = new_k
        self._fit = new_k <= k_fit * 1.0001
        self._schedule_redraw()

    def _on_wheel(self, e):
        up = getattr(e, "num", None) == 4 or getattr(e, "delta", 0) > 0
        self._zoom_at(PV_ZOOM_STEP if up else 1 / PV_ZOOM_STEP, e.x, e.y)

    def _on_press(self, e):
        self._drag = (e.x, e.y, self.ox, self.oy)
        if not self._fit:
            self.canvas.configure(cursor="fleur")

    def _on_drag(self, e):
        if self._drag is None or self._fit:
            return
        sx, sy, ox0, oy0 = self._drag
        self.ox = ox0 + (e.x - sx)
        self.oy = oy0 + (e.y - sy)
        self._schedule_redraw()

    def _on_release(self, e):
        self._drag = None
        self.canvas.configure(cursor="")

    def _on_motion(self, e):
        if self.k <= 0:
            return
        dxm = (e.x - self.ox) / self.k                 # координаты вида (повёрнут на 180°)
        dym = (e.y - self.oy) / self.k
        u = (PV_SCREEN_W_MM - PV_ORIGIN_MM[0]) - dxm   # X растёт влево от начала координат
        v = (PV_SCREEN_H_MM - PV_ORIGIN_MM[1]) - dym   # Y растёт вверх
        inside_view = (self.ML <= e.x <= self.canvas.winfo_width() - self.MR and
                       self.MT <= e.y <= self.canvas.winfo_height() - self.MB)
        if inside_view and 0 <= dxm <= PV_WORLD_W_MM and 0 <= dym <= PV_WORLD_H_MM:
            self.cursor_lbl.configure(
                text=f"X: {u:.2f} мм ({u * PV_PX_PER_MM_X:.0f} px)    "
                     f"Y: {v:.2f} мм ({v * PV_PX_PER_MM_Y:.0f} px)")
        else:
            self.cursor_lbl.configure(text="")

    # ---------- отрисовка ----------
    def _schedule_redraw(self):
        if self._redraw_job is None:
            self._redraw_job = self.after(15, self.redraw)

    def _schedule_crisp(self):
        if self._idle_job is not None:
            self.after_cancel(self._idle_job)
        self._idle_job = self.after(150, self._request_crisp)

    def _request_crisp(self):
        self._idle_job = None
        if self._redraw_job is not None:          # вид ещё меняется — подождём
            self._schedule_crisp()
            return
        if (self.data is None or self._view_key is None or self._view_region is None
                or self.k <= PV_CRISP_MIN_K):
            return
        key = self._view_key
        if key == self._crisp_pending:
            return
        self._crisp_pending = key
        self._crisp_token += 1
        threading.Thread(
            target=self._crisp_worker,
            args=(self._crisp_token, key, self.data, self._view_params, self._view_region, self.k),
            daemon=True).start()

    def _crisp_worker(self, token, key, data, params, region, k):
        try:
            vx0, vy0, w_px, h_px = region
            img = render_region(data, params, vx0, vy0, w_px, h_px, k, k, PV_CRISP_OVERSAMPLE, binarize=False)
            img = img.transpose(Image.Transpose.ROTATE_180)          # вид повёрнут на 180°
            self._q.put(("crisp", token, key, img))
        except Exception:  # noqa: BLE001  (останется быстрая картинка)
            pass

    @staticmethod
    def _ruler_step(k):
        """Шаг линейки в мм, чтобы подписи не слипались (≥ 55 px между метками)."""
        for s in (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 25, 50, 100):
            if s * k >= 55:
                return s
        return 100

    def _seg(self, x0, y0, x1, y1, vp, **kw):
        """Отрезок вдоль оси, обрезанный по видимой области."""
        vx0, vy0, vx1, vy1 = vp
        if x0 == x1:
            if not (vx0 <= x0 <= vx1):
                return
            y0, y1 = max(min(y0, y1), vy0), min(max(y0, y1), vy1)
            if y1 <= y0:
                return
        else:
            if not (vy0 <= y0 <= vy1):
                return
            x0, x1 = max(min(x0, x1), vx0), min(max(x0, x1), vx1)
            if x1 <= x0:
                return
        self.canvas.create_line(x0, y0, x1, y1, **kw)

    def _rect(self, x0, y0, x1, y1, vp, **kw):
        self._seg(x0, y0, x1, y0, vp, **kw)
        self._seg(x0, y1, x1, y1, vp, **kw)
        self._seg(x0, y0, x0, y1, vp, **kw)
        self._seg(x1, y0, x1, y1, vp, **kw)

    def redraw(self):
        self._redraw_job = None
        c = self.canvas
        c.delete("all")
        avail_w, avail_h, k_fit = self._viewport()
        if avail_w < 60 or avail_h < 40 or k_fit <= 0:
            return
        cw, ch = c.winfo_width(), c.winfo_height()
        SW, SH = PV_SCREEN_W_MM, PV_SCREEN_H_MM

        # Вид повёрнут на 180°. «Экранные» координаты вида: d = (SW - x, SH - y), где (x, y) — мм экрана
        # принтера; точка d = (0, 0) (дальний угол экрана) лежит в левом верхнем углу области.
        # k — px холста на 1 мм, (ox, oy) — положение d = (0, 0) на холсте.
        if self._fit or self.k <= 0:
            k = k_fit
            ox = float(self.ML + avail_w - PV_WORLD_W_MM * k)       # прижато к правому нижнему углу
            oy = float(self.MT + avail_h - PV_WORLD_H_MM * k)
            self._fit = True
        else:
            k = min(max(self.k, k_fit), PV_K_MAX)
            ox, oy = self._clamp_offsets(self.ox, self.oy, k, avail_w, avail_h)
        self.k, self.ox, self.oy = k, ox, oy
        self.zoom_lbl.configure(text=f"Масштаб ×{k / k_fit:.1f}")

        vp_x0, vp_y0 = self.ML, self.MT
        vp_x1, vp_y1 = self.ML + avail_w, self.MT + avail_h
        vp = (vp_x0, vp_y0, vp_x1, vp_y1)
        sw, sh = SW * k, SH * k                    # реальный экран на холсте

        # Видимая часть экрана принтера на холсте
        ix0, iy0 = max(ox, vp_x0), max(oy, vp_y0)
        ix1, iy1 = min(ox + sw, vp_x1), min(oy + sh, vp_y1)
        w_px, h_px = int(round(ix1 - ix0)), int(round(iy1 - iy0))

        params = self._params()
        self._view_key = None
        self._view_region = None
        self._view_params = params

        if w_px > 0 and h_px > 0:
            if self.data is not None and self._frame_img is not None:
                # Какая область экрана (мм) видна: при развороте на 180° d -> SW - d
                sx0, sy0 = SW - (ix1 - ox) / k, SH - (iy1 - oy) / k
                sx1, sy1 = SW - (ix0 - ox) / k, SH - (iy0 - oy) / k
                key = (round(ox, 2), round(oy, 2), round(k, 4), w_px, h_px) + params
                self._view_key = key
                self._view_region = (sx0, sy0, w_px, h_px)

                if k > PV_CRISP_MIN_K and self._crisp is not None and self._crisp[0] == key:
                    img = self._crisp[1]                      # чёткая картинка готова (уже повёрнута)
                else:
                    # Быстрая картинка из базового кадра (пока считается чёткая)
                    fw, fh = self._frame_img.size
                    fx, fy = fw / SW, fh / SH
                    box = (max(0.0, sx0 * fx), max(0.0, sy0 * fy), min(float(fw), sx1 * fx), min(float(fh), sy1 * fy))
                    img = self._frame_img.resize((w_px, h_px), Image.Resampling.BILINEAR, box=box)
                    img = img.transpose(Image.Transpose.ROTATE_180)
                    if k > PV_CRISP_MIN_K and key != self._crisp_pending:
                        self._schedule_crisp()

                self._tkimg = ImageTk.PhotoImage(img)
                c.create_image(ix0, iy0, anchor="nw", image=self._tkimg)
            else:
                c.create_rectangle(ix0, iy0, ix1, iy1, fill="black", outline="")
                c.create_text((vp_x0 + vp_x1) / 2, (vp_y0 + vp_y1) / 2, text=self.message,
                              fill=self.FG, justify="center", width=max(100, avail_w - 40))

        # Граница экрана принтера
        self._rect(ox, oy, ox + sw, oy + sh, vp, fill="#8a8a8a")

        def to_canvas(X, Y):
            """Точка экрана принтера (мм) -> холст (вид повёрнут на 180°)."""
            return ox + (SW - X) * k, oy + (SH - Y) * k

        # Контур платы после сдвига и поворота (пунктир) и центр поворота
        if self.data is not None:
            d = self.data
            _, T = adjust_transforms(d, params[1], params[4], params[2], params[3])
            flat = []
            for X, Y in board_polygon_mm(d, T):
                flat += list(to_canvas(X, Y))
            c.create_polygon(*flat, outline=self.BOARD_BOX, fill="", dash=(4, 3))
            ccx, ccy = to_canvas(*_mat_apply(T, d["bx"] + d["w_mm"] / 2, d["by"] + d["h_mm"] / 2))
            c.create_line(ccx - 6, ccy, ccx + 6, ccy, fill=self.BOARD_BOX)
            c.create_line(ccx, ccy - 6, ccx, ccy + 6, fill=self.BOARD_BOX)

        # Поля вокруг видимой области закрываем (контур платы мог выйти за её пределы)
        for rect in ((0, 0, cw, vp_y0), (0, vp_y1, cw, ch), (0, vp_y0, vp_x0, vp_y1), (vp_x1, vp_y0, cw, vp_y1)):
            c.create_rectangle(*rect, fill=self.BG, outline="")

        # Пользовательские координаты: начало — угол платы при нулевой коррекции; X растёт влево, Y — вверх
        OX, OY = PV_ORIGIN_MM
        ocx, ocy = to_canvas(OX, OY)
        font = ("TkDefaultFont", 8)
        step = self._ruler_step(k)
        u_max, v_max = SW - OX, SH - OY                       # дальние края экрана
        u_min = v_min = -PV_NEG_MARGIN_MM                      # запас в отрицательную сторону

        # Линейка X — по нижнему краю
        lo = max((ocx - vp_x1) / k, u_min)
        hi = min((ocx - vp_x0) / k, u_max)
        for i in range(int(math.ceil(lo / step - 1e-9)), int(math.floor(hi / step + 1e-9)) + 1):
            u = i * step
            x = ocx - u * k
            c.create_line(x, vp_y1, x, vp_y1 + 6, fill=self.FG)
            c.create_text(x, vp_y1 + 8, text=f"{round(u, 3):g}", anchor="n", fill=self.FG, font=font)

        # Линейка Y — по правому краю
        lo = max((ocy - vp_y1) / k, v_min)
        hi = min((ocy - vp_y0) / k, v_max)
        for i in range(int(math.ceil(lo / step - 1e-9)), int(math.floor(hi / step + 1e-9)) + 1):
            v = i * step
            y = ocy - v * k
            c.create_line(vp_x1, y, vp_x1 + 6, y, fill=self.FG)
            c.create_text(vp_x1 + 8, y, text=f"{round(v, 3):g}", anchor="w", fill=self.FG, font=font)

        c.create_text((vp_x0 + vp_x1) / 2, ch - 3, text="X, мм (влево)", anchor="s", fill=self.FG, font=font)
        c.create_text(cw - 8, (vp_y0 + vp_y1) / 2, text="Y, мм (вверх)", angle=90, fill=self.FG, font=font)

        # Начало координат (0, 0) и оси — когда оно в поле зрения
        if vp_x0 - 0.5 <= ocx <= vp_x1 + 0.5 and vp_y0 - 0.5 <= ocy <= vp_y1 + 0.5:
            c.create_line(ocx, ocy, ocx - 64, ocy, fill=self.ORIGIN, width=2, arrow="last", arrowshape=(10, 12, 4))
            c.create_line(ocx, ocy, ocx, ocy - 64, fill=self.ORIGIN, width=2, arrow="last", arrowshape=(10, 12, 4))
            c.create_text(ocx - 72, ocy - 12, text="X", anchor="e", fill=self.ORIGIN, font=("TkDefaultFont", 9, "bold"))
            c.create_text(ocx + 12, ocy - 72, text="Y", anchor="w", fill=self.ORIGIN, font=("TkDefaultFont", 9, "bold"))
            c.create_oval(ocx - 4, ocy - 4, ocx + 4, ocy + 4, fill=self.ORIGIN, outline="")
            c.create_text(ocx + 7, ocy + 7, text="(0, 0)", anchor="nw", fill=self.ORIGIN, font=font)


# ==========================================================
# ОКНО (обёртка над функциями выше)
# ==========================================================
if getattr(sys, "frozen", False):          # на случай сборки в .exe
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent

TEMP_PNG = "temp_img.png"            # как в исходнике: относительный путь в папке программы
REF_PM5S = "ref.pm5s"
TEMPLATE_UVTOP = "LayerImport.uvtop"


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


class _QueueWriter(io.TextIOBase):
    """Перехватывает print() исходных функций и отправляет строки в лог окна."""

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


class PrinterSettingsDialog(tk.Toplevel):
    """Окно настроек принтера. По «Сохранить» вызывает on_apply(настройки); сохранение в файл делает вызывающий."""

    def __init__(self, parent, current, on_apply):
        super().__init__(parent)
        self.title("Настройки принтера")
        self.transient(parent)
        self.resizable(False, False)
        self.on_apply = on_apply
        self.vars = {k: tk.StringVar(value=self._show(current[k])) for k in PRINTER_DEFAULTS}

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        def group(title, fields, hint=None):
            box = ttk.LabelFrame(body, text=title, padding=8)
            box.pack(fill="x", pady=(0, 8))
            for col, (key, label) in enumerate(fields):
                ttk.Label(box, text=label).grid(row=0, column=2 * col, sticky="w", padx=(0 if col == 0 else 14, 4))
                e = ttk.Entry(box, textvariable=self.vars[key], width=11)
                e.grid(row=0, column=2 * col + 1)
                e.bind("<KeyRelease>", lambda ev: self._update_info())
            if hint:
                ttk.Label(box, text=hint, foreground="#777777", wraplength=380, justify="left").grid(
                    row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))

        group("Размер экрана, мм", [("screen_width_mm", "ширина"), ("screen_height_mm", "высота")])
        group("Разрешение экрана, пиксели", [("screen_width_px", "ширина"), ("screen_height_px", "высота")],
              "Файл ref.pm5s должен быть в том же разрешении.")
        group("Сдвиг начала координат, мм", [("origin_offset_x_mm", "по X"), ("origin_offset_y_mm", "по Y")],
              "От правого нижнего угла предпросмотра (левого верхнего угла экрана принтера). "
              "Определяет, куда на экране ложится плата.")
        group("Время между засветами, с", [("exposure_interval_s", "время")],
              "Пока не используется — задел на будущее.")

        self.info = ttk.Label(body, text="")
        self.info.pack(anchor="w", pady=(0, 8))

        btns = ttk.Frame(body)
        btns.pack(fill="x")
        ttk.Button(btns, text="По умолчанию", command=self._defaults).pack(side="left")
        ttk.Button(btns, text="Сохранить", command=self._save).pack(side="right")
        ttk.Button(btns, text="Отмена", command=self.destroy).pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda e: self._save())
        self.bind("<Escape>", lambda e: self.destroy())
        self._update_info()
        self.geometry(f"+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 80}")
        try:                                   # модальное окно
            self.wait_visibility()
            self.grab_set()
        except tk.TclError:
            pass

    @staticmethod
    def _show(v):
        return str(v) if isinstance(v, int) else (f"{v:.6f}".rstrip("0").rstrip(".") or "0")

    def _raw(self):
        return {k: v.get() for k, v in self.vars.items()}

    def _update_info(self):
        """Размер пикселя по введённым значениям (для самопроверки)."""
        vals = {}
        for key in ("screen_width_mm", "screen_height_mm", "screen_width_px", "screen_height_px"):
            v, err = check_printer_value(key, self.vars[key].get())
            if err:
                self.info.configure(text="")
                return
            vals[key] = v
        px = 1000.0 * vals["screen_width_mm"] / vals["screen_width_px"]
        py = 1000.0 * vals["screen_height_mm"] / vals["screen_height_px"]
        self.info.configure(text=f"Размер пикселя: {px:.2f} × {py:.2f} мкм")

    def _defaults(self):
        for k, v in PRINTER_DEFAULTS.items():
            self.vars[k].set(self._show(v))
        self._update_info()

    def _save(self):
        st, errors = validate_printer_values(self._raw())
        if errors:
            messagebox.showerror("Настройки принтера", "\n".join(errors), parent=self)
            return
        self.on_apply(st)
        self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("KiCad SVG / Gerber → .pm5s (Photon Mono M5s)")
        self.geometry("1240x820")
        self.minsize(1000, 660)

        self.svg_var = tk.StringVar()
        self.invert_var = tk.BooleanVar(value=False)
        self.mirror_var = tk.BooleanVar(value=False)
        self.exposure_var = tk.StringVar(value="")      # выдержка, с (пусто — как в ref.pm5s)
        self._busy = False

        self.msgs = queue.Queue()
        self._last_open_dir = str(Path.home())

        self._build_ui()

        # Предпросмотр обновляется автоматически при смене параметров и файла
        self.invert_var.trace_add("write", lambda *_: self.panel.refresh())
        self.mirror_var.trace_add("write", lambda *_: self.panel.refresh())
        self.bind("<FocusIn>", lambda e: self.panel.check_file_changed())
        self.bind_all("<Control-KeyPress>", self._on_ctrl_key)       # Ctrl+S — сохранить (любая раскладка)

        self.after(100, self._poll_queue)

    # ---------- интерфейс ----------
    def _build_ui(self):
        frm = ttk.Frame(self, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)

        # строка выбора файла
        row0 = ttk.Frame(frm)
        row0.grid(row=0, column=0, sticky="ew")
        row0.columnconfigure(1, weight=1)
        self.btn_open = ttk.Button(row0, text="Выбрать файл…", command=self.choose_file)
        self.btn_open.grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(row0, textvariable=self.svg_var, state="readonly").grid(row=0, column=1, sticky="ew")
        self.btn_settings = ttk.Button(row0, text="Настройки принтера…", command=self.open_printer_settings)
        self.btn_settings.grid(row=0, column=2, sticky="e", padx=(8, 0))

        # параметры + сохранить
        row1 = ttk.Frame(frm)
        row1.grid(row=1, column=0, sticky="ew", pady=8)
        row1.columnconfigure(0, weight=1)
        opts = ttk.LabelFrame(row1, text="Параметры", padding=(10, 6))
        opts.grid(row=0, column=0, sticky="ew")
        self.chk_invert = ttk.Checkbutton(
            opts, text="Инвертировать (негатив)", variable=self.invert_var)
        self.chk_invert.pack(side="left")
        self.chk_mirror = ttk.Checkbutton(
            opts, text="Отзеркалить (для B.Cu)", variable=self.mirror_var)
        self.chk_mirror.pack(side="left", padx=(18, 0))
        ttk.Label(opts, text="Засветка, с:").pack(side="left", padx=(24, 4))
        self.ent_exposure = ttk.Entry(opts, textvariable=self.exposure_var, width=7)
        self.ent_exposure.pack(side="left")
        ttk.Label(opts, text="(пусто — как в ref.pm5s)", foreground="#777777").pack(side="left", padx=(6, 0))
        self.btn_save = ttk.Button(row1, text="Сохранить…", command=self.save)
        self.btn_save.grid(row=0, column=1, sticky="ns", padx=(10, 0), ipadx=18)

        # встроенный предпросмотр с коррекцией положения
        self.panel = PreviewPanel(frm, self.invert_var, self.mirror_var)
        self.panel.grid(row=2, column=0, sticky="nsew")
        frm.rowconfigure(2, weight=1)

        self.progress = ttk.Progressbar(frm, mode="indeterminate")
        self.progress.grid(row=3, column=0, sticky="ew", pady=(8, 4))

        log_frame = ttk.Frame(frm)
        log_frame.grid(row=4, column=0, sticky="ew")
        self.log_text = tk.Text(log_frame, height=6, state="disabled", wrap="word")
        sb = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

    def _set_busy(self, busy):
        state = ["disabled"] if busy else ["!disabled"]
        for w in (self.btn_open, self.btn_save, self.btn_settings, self.chk_invert, self.chk_mirror, self.ent_exposure):
            w.state(state)
        self._busy = busy
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()

    def log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ---------- действия ----------
    def choose_file(self):
        gerber_mask = " ".join("*" + e for e in GERBER_EXTS)
        path = filedialog.askopenfilename(
            parent=self, title="Выберите SVG (KiCad) или Gerber (.gbr) файл платы",
            initialdir=self._last_open_dir,
            filetypes=[("SVG и Gerber", f"*.svg {gerber_mask}"),
                       ("SVG (KiCad)", "*.svg"),
                       ("Gerber", gerber_mask),
                       ("Все файлы", "*.*")])
        if path:  # при отмене текущий выбор остаётся
            self.svg_var.set(path)
            self._last_open_dir = os.path.dirname(path)
            self.log(f"Выбран файл: {path}")
            if is_gerber(path):
                outline = find_gerber_outline(path)
                if outline:
                    self.log(f"Gerber: контур платы найден ({outline.name}) — границы платы будут по нему")
                elif not _looks_like_outline(path):
                    self.log("Gerber: файл контура (Edge.Cuts) рядом не найден — границы будут по самому слою")
            self.panel.set_source(path)

    def open_printer_settings(self):
        if self._busy:
            return
        PrinterSettingsDialog(self, PRINTER, self._apply_printer_settings)

    def _apply_printer_settings(self, st):
        """Применить настройки принтера, сохранить в printer_settings.ini и обновить предпросмотр."""
        apply_printer_settings(st)
        try:
            save_printer_settings(st)
            self.log(f"Настройки принтера применены и сохранены: {printer_settings_path()}")
        except OSError as e:
            self.log(f"Настройки применены, но файл не записан: {e}")
            messagebox.showwarning("Настройки принтера",
                                   f"Настройки применены, но сохранить файл не удалось:\n{e}", parent=self)
        self.panel.on_printer_settings_changed()

    def _on_ctrl_key(self, e):
        """Ctrl+S при любой раскладке (на русской клавише S соответствует «ы», код клавиши 83 в Windows)."""
        if e.keysym.lower() in ("s", "cyrillic_yeru") or (sys.platform == "win32" and e.keycode == 83):
            self.save()
            return "break"

    def save(self):
        if self._busy:
            return
        svg = self.svg_var.get()
        if not svg:
            messagebox.showwarning("Нет файла", "Сначала выберите SVG или Gerber файл.", parent=self)
            return
        if not os.path.isfile(svg):
            messagebox.showerror("Файл не найден", f"Файл не существует:\n{svg}", parent=self)
            return

        missing = [n for n in (REF_PM5S, TEMPLATE_UVTOP) if not os.path.exists(n)]
        if missing:
            messagebox.showerror(
                "Не хватает файлов",
                f"В папке программы не найдено: {', '.join(missing)}\n\n{APP_DIR}", parent=self)
            return

        downloads = Path.home() / "Downloads"
        default_name = Path(svg).stem + ".pm5s"

        path = filedialog.asksaveasfilename(
            parent=self, title="Сохранить файл .pm5s",
            initialdir=str(downloads if downloads.exists() else Path.home()),
            initialfile=default_name,
            defaultextension=".pm5s",
            filetypes=[("Anycubic Photon Mono M5s", "*.pm5s"), ("Все файлы", "*.*")])

        if path:
            if not path.lower().endswith(".pm5s"):
                path += ".pm5s"
            out = Path(path)
        else:
            # Окно закрыли — стандартное имя в «Загрузки»
            downloads.mkdir(parents=True, exist_ok=True)
            out = unique_path(downloads / default_name)
            self.log(f"Путь не выбран — сохраняю в «Загрузки» как {out.name}")

        # Снимок настроек на момент нажатия; сами переключатели, файл и коррекцию НЕ трогаем
        invert = self.invert_var.get()
        mirror = self.mirror_var.get()
        self.panel.commit_entries()                      # значения, введённые, но не подтверждённые Enter
        adj = self.panel.get_adjust()
        exposure = None
        exposure_text = self.exposure_var.get().strip().replace(",", ".")
        if exposure_text:
            try:
                exposure = float(exposure_text)
                if exposure <= 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Засветка", "Продолжительность засветки — положительное число секунд "
                                                 "(или оставьте поле пустым).", parent=self)
                return

        self._set_busy(True)
        self.log(f"Старт: инверсия={'да' if invert else 'нет'}, зеркало={'да' if mirror else 'нет'}")
        if not adjustments_are_identity(adj):
            self.log(f"Коррекция: сдвиг X {adj['dx']:.4g} мм, Y {adj['dy']:.4g} мм; "
                     f"поворот {adj['angle']:.4g}°; эквидистанта {adj['offset']:.4g} мм")
        if exposure is not None:
            self.log(f"Засветка: {exposure:g} с")
        threading.Thread(target=self._worker, args=(svg, str(out), invert, mirror, adj, exposure),
                         daemon=True).start()

    # ---------- фоновая работа: те же вызовы, что в __main__ исходника ----------
    def _worker(self, svg, out, invert, mirror, adj, exposure=None):
        writer = _QueueWriter(self.msgs)
        try:
            with contextlib.redirect_stdout(writer):
                if not adjustments_are_identity(adj):
                    # Есть сдвиг / поворот / эквидистанта — рендер с коррекцией (тот же, что в предпросмотре)
                    render_adjusted_png(svg, TEMP_PNG, invert, mirror, adj)
                elif is_gerber(svg):
                    convert_gerber_to_perfect_12k_png(
                        input_gbr_path=svg,
                        output_png_path=TEMP_PNG,
                        corner='top_left',
                        invert_mask=invert,
                        mirror_horizontal=mirror,
                    )
                else:
                    convert_kicad_svg_to_perfect_12k_png(
                        input_svg_path=svg,
                        output_png_path=TEMP_PNG,
                        corner='top_left',
                        invert_mask=invert,
                        mirror_horizontal=mirror,
                    )
                ok = replace_layer_via_uvtop(output_pm5s=out, TARGET_PNG=TEMP_PNG)
                warn = None
                if ok and exposure is not None and not set_exposure_time(out, exposure):
                    warn = ("Выдержку установить не удалось (подробности в логе) — в файле осталась "
                            "выдержка из ref.pm5s.")
                writer.flush()
            if ok:
                self.msgs.put(("done", out, warn))
            else:
                self.msgs.put(("error", "Не удалось заменить слой в .pm5s — подробности в логе."))
        except Exception as e:  # noqa: BLE001
            writer.flush()
            self.msgs.put(("error", f"{type(e).__name__}: {e}"))

    def _poll_queue(self):
        try:
            while True:
                kind, *data = self.msgs.get_nowait()
                if kind == "log":
                    self.log(data[0])
                elif kind == "done":
                    self._set_busy(False)
                    self.log(f"ГОТОВО: {data[0]}")
                    if data[1]:
                        messagebox.showwarning("Готово, но есть замечание",
                                               f"Файл сохранён:\n{data[0]}\n\n{data[1]}", parent=self)
                    else:
                        messagebox.showinfo("Готово", f"Файл сохранён:\n{data[0]}", parent=self)
                elif kind == "error":
                    self._set_busy(False)
                    self.log("ОШИБКА: " + data[0])
                    messagebox.showerror("Ошибка", data[0], parent=self)
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)


if __name__ == "__main__":
    # Как при запуске исходника из папки проекта: относительные пути
    # (temp_img.png, ref.pm5s, LayerImport.uvtop) считаются от папки программы
    os.chdir(APP_DIR)
    try:  # чёткий интерфейс на HiDPI-мониторах Windows
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    _settings, _warnings = load_printer_settings()      # printer_settings.ini (создаётся при первом запуске)
    apply_printer_settings(_settings)
    _app = App()
    for _w in _warnings:
        _app.log(_w)
    _app.mainloop()
