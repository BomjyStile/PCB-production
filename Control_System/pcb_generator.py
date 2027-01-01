#!/usr/bin/env python3
"""Генератор G-code печатной платы: сверловка, карманы, контур.

Из консоли:  python pcb_generator.py
Из программы:
    from pcb_generator import generate_gcode, Mill, Drill, MillSettings, DrillSettings
    result = generate_gcode("папка", milling=MillSettings(...), drilling=DrillSettings(...))

Размеры в мм, подачи в мм/мин, обороты в об/мин.
Ноль XY в G-code: левый нижний угол габарита платы. Файл pcb_geometry.py должен лежать рядом.
"""
import json
import math
import re
import sys
import warnings
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

import pcb_geometry as geo

DIA_TOL = 0.005    # допуск совпадения диаметра сверла и отверстия
REACH_TOL = 0.05   # допустимый недорез контура фрезой


# ---------- параметры ----------

@dataclass(frozen=True)
class Mill:
    diameter: float
    feed_per_mm: float  # макс. подача при слое 1 мм; для слоя h макс. подача = feed_per_mm / h


@dataclass(frozen=True)
class Drill:
    diameter: float
    max_plunge: float   # макс. вертикальная подача
    max_feed: float     # макс. горизонтальная подача (рассверливание)


@dataclass
class MillSettings:
    tools: List[Mill]
    depth: float                    # общая глубина
    safe_z: float
    spindle: int
    travel_feed: float              # подача холостых перемещений
    feed: Optional[float] = None    # None: рассчитать по слою
    layer: Optional[float] = None   # None: рассчитать по подаче
    multipass: bool = True
    margin: float = 0.0             # отступ траектории наружного контура
    tabs: int = 4                   # перемычки: 0, 2 или 4
    tab_width: float = 1.5
    clear_pockets: bool = True      # выбирать карман целиком


@dataclass
class DrillSettings:
    tools: List[Drill]
    depth: float
    safe_z: float
    spindle: int
    travel_feed: float
    feed: Optional[float] = None    # None: максимальные подачи сверла
    layer: float = 0.3              # слой при рассверливании


@dataclass
class Result:
    files: List[Path] = field(default_factory=list)
    report: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def refuse(problem, tools):
    """Обработчик по умолчанию: молча ничего не пропускаем."""
    raise ValueError(f"{problem} Передайте в generate_gcode обработчик choose.")


# ---------- G-code ----------

class Program:
    """G-code одного инструмента."""

    def __init__(self, s):
        self.s, self.lines = s, []
        self.z = s.safe_z

    def lift(self):
        self.z = self.s.safe_z
        return f"G1 Z{self.z:.3f} F{self.s.travel_feed:.1f}"

    def travel(self, p):
        self.lines += [self.lift(), f"G1 X{p[0]:.4f} Y{p[1]:.4f} F{self.s.travel_feed:.1f}"]
        self.z = min(self.s.safe_z, 1.0)  # быстрый подход к поверхности
        self.lines.append(f"G1 Z{self.z:.3f} F{self.s.travel_feed:.1f}")

    def plunge(self, depth, feed):
        self.z = -depth
        self.lines.append(f"G1 Z{self.z:.3f} F{feed:.1f}")

    def cut(self, p, feed):
        self.lines.append(f"G1 X{p[0]:.4f} Y{p[1]:.4f} F{feed:.1f}")

    def circle(self, center, r, feed):
        """Полный круг против часовой стрелки из точки (cx + r, cy)."""
        self.lines.append(f"G3 X{center[0] + r:.4f} Y{center[1]:.4f} I{-r:.4f} J0 F{feed:.1f}")

    def text(self):
        head = ["G21", "G90", "G94", "G17",
                f"G1 Z{self.s.safe_z:.3f} F{self.s.travel_feed:.1f}",
                f"M3 S{int(self.s.spindle)}", "G4 P2"]
        return "\n".join(head + self.lines + [self.lift(), "M5", "M30"]) + "\n"


# ---------- сверловка ----------

def pick_drill(dia, count, s, choose):
    exact = [d for d in s.tools if abs(d.diameter - dia) <= DIA_TOL + 1e-9]
    if exact:
        return min(exact, key=lambda d: abs(d.diameter - dia))
    smaller = [d for d in s.tools if d.diameter < dia]
    if smaller:  # рассверливаем самым большим из меньших
        return max(smaller, key=lambda d: d.diameter)
    return choose(f"Отверстия Ø{dia:.3f} ({count} шт.) меньше любого сверла.", s.tools)


def drill_holes(program, drill, dia, holes, s):
    plunge = min(s.feed or drill.max_plunge, drill.max_plunge)
    side = min(s.feed or drill.max_feed, drill.max_feed)
    radius = (dia - drill.diameter) / 2
    for _, x, y in geo.nearest_order(holes):
        program.travel((x, y))
        if radius <= DIA_TOL / 2:
            program.plunge(s.depth, plunge)
            continue
        step = 0.4 * drill.diameter  # кольца перекрываются, столбик в центре не остаётся
        radii = [min(radius, step * i) for i in range(1, math.ceil(radius / step - 1e-9) + 1)]
        for depth in geo.depths(s.depth, s.layer):
            program.cut((x, y), side)
            program.plunge(depth, plunge)
            for r in radii:
                program.cut((x + r, y), side)
                program.circle((x, y), r, side)


# ---------- фрезеровка ----------

def cut_params(mill, s, warn):
    """(высота слоя, подача): недостающее вычисляется из feed_per_mm фрезы."""
    feed, layer = s.feed, s.layer if s.multipass else s.depth
    if feed is None and layer is None:
        raise ValueError("Укажите подачу фрезеровки или высоту слоя")
    if layer is None:
        layer = mill.feed_per_mm / feed
    layer = min(layer, s.depth)
    limit = mill.feed_per_mm / layer
    if feed is not None and feed > limit + 1e-9:
        warn(f"Фреза Ø{mill.diameter:g}: подача снижена с {feed:g} до {limit:.1f}")
    return layer, limit if feed is None else min(feed, limit)


def paths(rings, distance, inverted):
    for d in (distance, distance + 0.001):  # второй заход для вырожденных случаев
        try:
            return geo.offset_loops(rings, d, inverted)
        except ValueError:
            pass
    return []


def reachable(rings, loops, offset):
    """Доходит ли фреза до всего контура (кроме скруглений в острых внутренних углах)."""
    if not loops:
        return False
    path, corners = geo.edges(loops), []
    for ring in rings:
        segments = geo.edges([ring])
        for (a, b), (_, c) in zip(segments, segments[1:] + segments[:1]):
            u, v = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
            turn = math.atan2(u[0] * v[1] - u[1] * v[0], u[0] * v[0] + u[1] * v[1])
            if turn > 0:
                corners.append((b, offset * math.tan(min(turn, 3.0) / 2) + REACH_TOL))
    limit = offset + REACH_TOL
    for a, b in geo.edges(rings):
        count = max(1, math.ceil(math.dist(a, b) / 0.25))
        for i in range(count):
            t = (i + 0.5) / count
            p = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            if any(math.dist(p, corner) <= size for corner, size in corners):
                continue
            if not any(geo.nearest_on(p, c, d)[0] <= limit for c, d in path):
                return False
    return True


def pick_mill(rings, name, margin, inverted, s, choose, warn):
    """Самая большая подходящая фреза: (фреза, траектории) или None."""
    for mill in sorted(s.tools, key=lambda m: -m.diameter):
        offset = mill.diameter / 2 + margin
        loops = paths(rings, offset, inverted)
        if reachable(rings, loops, offset):
            return mill, loops
    mill = choose(f"{name}: ни одна фреза не выполнит операцию полностью.", s.tools)
    if mill is None:
        warn(f"{name}: пропущено")
        return None
    offset = mill.diameter / 2 + margin
    loops = paths(rings, offset, inverted)
    if not loops:
        warn(f"{name}: фреза Ø{mill.diameter:g} не помещается, пропущено")
        return None
    if not reachable(rings, loops, offset):
        warn(f"{name}: фрезой Ø{mill.diameter:g} часть контура не будет обработана")
    return mill, loops


def cut_path(program, path, layers, feed):
    closed = math.dist(path[0], path[-1]) < 1e-6
    program.travel(path[0])
    for i, depth in enumerate(layers):
        part = path if closed or i % 2 == 0 else path[::-1]  # участок между перемычками
        program.plunge(depth, feed / 3)
        for point in part[1:]:
            program.cut(point, feed)


def mill_board(rings, s, choose, warn, report, program_for):
    holes = [r for r in rings if geo.area(r) > 0]   # вырезы идут против часовой
    outers = [r for r in rings if geo.area(r) < 0]

    for hole in holes:
        xs, ys = zip(*hole)
        name = (f"Карман X{min(xs):.2f} Y{min(ys):.2f} "
                f"({max(xs) - min(xs):.2f}x{max(ys) - min(ys):.2f} мм)")
        group = [hole] + [r for r in rings
                          if r is not hole and geo.inside(r[0], geo.edges([hole]))]
        picked = pick_mill(group, name, 0.0, True, s, choose, warn)
        if not picked:
            continue
        mill, wall = picked
        levels = [wall]
        if s.clear_pockets:
            r = mill.diameter / 2
            while True:
                inner = paths(group, r + 0.8 * r * len(levels), True)
                if not inner:
                    break
                levels.append(inner)
        layer, feed = cut_params(mill, s, warn)
        program = program_for(1, "pockets", mill, s)
        for level in reversed(levels):  # от середины к стенке
            for loop in level:
                cut_path(program, loop, geo.depths(s.depth, layer), feed)
        report.append(f"{name}: фреза Ø{mill.diameter:g}, слой {layer:.2f}, подача {feed:.1f}")

    picked = pick_mill(outers, "Наружный контур", s.margin, False, s, choose, warn)
    if not picked:
        return
    mill, loops = picked
    layer, feed = cut_params(mill, s, warn)
    program = program_for(2, "contour", mill, s)
    for loop in loops:
        parts = geo.toolpaths(loop, s.tabs, s.tab_width, mill.diameter)
        if s.tabs and len(parts) == 1 and parts[0] is loop:
            warn("Контур слишком мал для перемычек, плата освободится")
        for part in parts:
            cut_path(program, part, geo.depths(s.depth, layer), feed)
    report.append(f"Контур: фреза Ø{mill.diameter:g}, слой {layer:.2f}, подача {feed:.1f}")


# ---------- главная функция ----------

def find_files(folder):
    """(файлы сверловки, Gerber контура) в папке."""
    files = sorted(p for p in Path(folder).iterdir() if p.is_file())
    drills = [p for p in files if p.suffix.lower() in (".drl", ".xln")]
    outlines = [p for p in files if p.suffix.lower() in (".gm1", ".gko")
                or (p.suffix.lower() == ".gbr" and re.search(r"edge.?cuts|outline", p.name, re.I))]
    return drills, outlines


def check_settings(s):
    if not s.tools:
        raise ValueError("Список инструментов пуст")
    numbers = [s.depth, s.safe_z, s.spindle, s.travel_feed]
    numbers += [value for tool in s.tools for value in asdict(tool).values()]
    numbers += [v for v in (s.feed, s.layer) if v is not None]
    if any(value <= 0 for value in numbers):
        raise ValueError("Размеры, подачи и обороты должны быть больше 0")


def generate_gcode(folder, milling=None, drilling=None, *, outline=None, out_dir=None,
                   choose=refuse):
    """Создаёт G-code по файлам из папки и возвращает Result.

    milling / drilling: параметры операции, None отключает операцию.
    outline: Gerber контура, если в папке их несколько.
    choose(problem, tools): возвращает инструмент (из списка или новый) или None (пропустить).
    """
    folder = Path(folder)
    out_dir = Path(out_dir) if out_dir else folder / "gcode"
    result, programs = Result(), {}
    warn = result.warnings.append
    for settings in filter(None, (milling, drilling)):
        check_settings(settings)
    if milling and milling.tabs not in (0, 2, 4):
        raise ValueError("Число перемычек: 0, 2 или 4")

    def program_for(order, kind, tool, s):
        return programs.setdefault((order, tool.diameter, kind, tool), Program(s))

    drill_files, outlines = find_files(folder)
    if outline:
        outlines = [Path(outline)]
    if len(outlines) > 1:
        raise ValueError(f"Несколько файлов контура, укажите outline: {[p.name for p in outlines]}")
    if milling and not outlines:
        raise FileNotFoundError("В папке нет Gerber контура (.gm1, .gko, Edge_Cuts.gbr)")
    if drilling and not drill_files:
        warn("В папке нет файлов сверловки (.drl, .xln)")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        rings = geo.build_board(geo.read_outline(outlines[0])) if outlines else []
        holes = {}
        for path in drill_files if drilling else []:
            _, dias, hits, inch = geo.read_excellon(path)
            for tool, points in hits.items():
                for point in points:
                    x, y = geo.to_mm(point, inch)
                    key = (round(dias[tool], 3), round(x, 3), round(y, 3))
                    holes[key] = (dias[tool], x, y)  # повторы из разных файлов не дублируются
    result.warnings += [str(w.message) for w in caught]

    if rings:
        board = geo.edges(rings)
        outside = sum(not geo.inside(h[1:], board) for h in holes.values())
        if outside:
            raise ValueError(f"Отверстий вне платы: {outside}. Проверьте начало координат файлов")

    # начало координат (X0 Y0) переносим в левый нижний угол платы
    if rings:
        x0 = min(x for ring in rings for x, _ in ring)
        y0 = min(y for ring in rings for _, y in ring)
        rings = [[(x - x0, y - y0) for x, y in ring] for ring in rings]
        holes = {key: (d, x - x0, y - y0) for key, (d, x, y) in holes.items()}
        result.report.append(f"Ноль XY: левый нижний угол платы (в файлах X{x0:.3f} Y{y0:.3f})")
    elif holes:
        warn("Нет Gerber контура: начало координат не перенесено")

    groups = {}
    for key, hole in sorted(holes.items()):
        groups.setdefault(key[0], []).append(hole)
    for dia, group in groups.items():
        drill = pick_drill(dia, len(group), drilling, choose)
        if drill is None:
            warn(f"Отверстия Ø{dia:.3f} ({len(group)} шт.) пропущены")
            continue
        if drill.diameter > dia + DIA_TOL:
            warn(f"Отверстия Ø{dia:.3f} получатся диаметром {drill.diameter:g}")
        how = "рассверливание" if dia - drill.diameter > DIA_TOL else "сверление"
        result.report.append(f"Ø{dia:.3f} x {len(group)}: сверло Ø{drill.diameter:g}, {how}")
        drill_holes(program_for(0, "drill", drill, drilling), drill, dia, group, drilling)

    if milling:
        mill_board(rings, milling, choose, warn, result.report, program_for)

    # пишем только после успешного расчёта всего задания
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.nc"):
        if re.fullmatch(r"\d\d_(drill|pockets|contour)_D[\d.]+\.nc", old.name):
            old.unlink()
    ordered = sorted(programs.items(), key=lambda item: item[0][:2])
    for number, ((_, dia, kind, _tool), program) in enumerate(ordered, 1):
        path = out_dir / f"{number:02d}_{kind}_D{dia:g}.nc"
        path.write_text(program.text())
        result.files.append(path)
    result.warnings = list(dict.fromkeys(result.warnings))
    return result


# ---------- консоль ----------

def ask(prompt, default=None, optional=False, zero=False):
    """Число из консоли. optional: можно оставить пустым ('-' очищает прежнее значение)."""
    while True:
        hint = " (Enter = авто)" if optional else ""
        if default is not None:
            hint = f" [{default:g}, '-' = авто]" if optional else f" [{default:g}]"
        text = input(f"{prompt}{hint}: ").strip().replace(",", ".")
        if optional and (text == "-" or (not text and default is None)):
            return None
        if not text and default is not None:
            return default
        try:
            value = float(text)
        except ValueError:
            print("  нужно число")
            continue
        if value > 0 or (zero and value == 0):
            return value
        print("  значение должно быть больше 0")


def ask_yes(prompt, default=True):
    text = input(f"{prompt} ({'Д/н' if default else 'д/Н'}): ").strip().lower()
    return default if not text else text[0] in "дy"


FIELDS = {Mill: "диаметр, макс. подача при слое 1 мм",
          Drill: "диаметр, макс. вертикальная подача, макс. горизонтальная подача"}


def ask_tool(cls, prompt="  инструмент"):
    """Строка вида '0.8 100 200'; пустая строка возвращает None."""
    while True:
        text = input(f"{prompt}: ").strip().replace(",", ".")
        if not text:
            return None
        try:
            values = [float(v) for v in text.split()]
            if len(values) == len(cls.__dataclass_fields__) and all(v > 0 for v in values):
                return cls(*values)
        except ValueError:
            pass
        print(f"  введите через пробел: {FIELDS[cls]}")


def ask_tools(cls, saved):
    if saved:
        tools = [cls(**t) for t in saved]
        print("Прежние инструменты:", *[tuple(t.values()) for t in saved])
        if ask_yes("Использовать их?"):
            return tools
    print(f"Вводите по одному: {FIELDS[cls]}. Пустая строка - конец списка.")
    tools = []
    while True:
        tool = ask_tool(cls)
        if tool:
            tools.append(tool)
        elif tools:
            return tools


def ask_milling(old):
    print("\n--- Фрезеровка контура и карманов ---")
    tools = ask_tools(Mill, old.get("tools"))
    depth = ask("Общая глубина фрезеровки", old.get("depth"))
    multipass = ask_yes("Многослойная фрезеровка?", old.get("multipass", True))
    while True:
        layer = ask("Высота слоя", old.get("layer"), optional=True) if multipass else None
        feed = ask("Подача фрезеровки", old.get("feed"), optional=True)
        if not multipass or layer or feed:
            break
        print("  нужно задать подачу или высоту слоя")
    return MillSettings(
        tools=tools, depth=depth, multipass=multipass, layer=layer, feed=feed,
        spindle=int(ask("Обороты шпинделя", old.get("spindle"))),
        safe_z=ask("Безопасная высота", old.get("safe_z")),
        travel_feed=ask("Подача холостых перемещений", old.get("travel_feed")),
        margin=ask("Отступ контура (margin)", old.get("margin", 0.0), zero=True),
        tabs=int(ask("Перемычек (0, 2, 4)", old.get("tabs", 4), zero=True)),
        tab_width=ask("Ширина перемычки", old.get("tab_width", 1.5)),
        clear_pockets=ask_yes("Выбирать карманы целиком?", old.get("clear_pockets", True)))


def ask_drilling(old):
    print("\n--- Сверловка ---")
    return DrillSettings(
        tools=ask_tools(Drill, old.get("tools")),
        depth=ask("Глубина сверловки", old.get("depth")),
        feed=ask("Подача (не выше максимумов сверла)", old.get("feed"), optional=True),
        spindle=int(ask("Обороты шпинделя", old.get("spindle"))),
        safe_z=ask("Безопасная высота", old.get("safe_z")),
        travel_feed=ask("Подача холостых перемещений", old.get("travel_feed")),
        layer=ask("Слой при рассверливании", old.get("layer", 0.3)))


def console_choose(problem, tools):
    cls = type(tools[0])
    print(f"\n{problem}")
    for number, tool in enumerate(tools, 1):
        print(f"  {number}. {tuple(asdict(tool).values())}")
    while True:
        text = input("Номер из списка, n - другой инструмент, Enter - пропустить: ").strip()
        if not text:
            return None
        if text.lower() == "n":
            return ask_tool(cls, f"  {FIELDS[cls]}")
        if text.isdigit() and 1 <= int(text) <= len(tools):
            return tools[int(text) - 1]


def main():
    while True:
        folder = Path(input("Папка с файлами платы: ").strip().strip('"'))
        if str(folder) != "." and folder.is_dir():
            break
        print("  папка не найдена")
    store = folder / "pcb_settings.json"
    try:
        saved = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}

    drills, outlines = find_files(folder)
    print("Сверловка:", ", ".join(p.name for p in drills) or "нет")
    print("Контур:", ", ".join(p.name for p in outlines) or "нет")
    outline = None
    if len(outlines) > 1:
        for number, path in enumerate(outlines, 1):
            print(f"  {number}. {path.name}")
        outline = outlines[min(int(ask("Номер файла контура", 1)), len(outlines)) - 1]

    milling = drilling = None
    if ask_yes("Фрезеровать контур и карманы?", bool(outlines)):
        milling = ask_milling(saved.get("milling", {}))
    if ask_yes("Сверлить отверстия?", bool(drills)):
        drilling = ask_drilling(saved.get("drilling", {}))
    if milling:
        saved["milling"] = asdict(milling)
    if drilling:
        saved["drilling"] = asdict(drilling)

    try:
        store.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        result = generate_gcode(folder, milling, drilling, outline=outline, choose=console_choose)
    except (OSError, ValueError) as error:
        sys.exit(f"Ошибка: {error}")

    print("", *result.report, sep="\n")
    for warning in result.warnings:
        print("ВНИМАНИЕ:", warning)
    print("\nФайлы:", *result.files, sep="\n  ")


if __name__ == "__main__":
    main()
