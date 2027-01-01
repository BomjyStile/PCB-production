"""Чтение Excellon и Gerber, геометрия контуров и траекторий."""
import math
import re
import warnings
from pathlib import Path

TOOL_DEF = re.compile(r"^T(\d+)[^XY]*?C(\d*\.?\d+)")
TOOL_SEL = re.compile(r"^T(\d+)$")
COORD_X = re.compile(r"X([+-]?(?:\d+\.?\d*|\.\d+))")
COORD_Y = re.compile(r"Y([+-]?(?:\d+\.?\d*|\.\d+))")


def read_excellon(path):
    """Возвращает (строки заголовка, {инструмент: диаметр мм}, {инструмент: точки}, дюймы)."""
    header, dias, hits = [], {}, {}
    inch = in_header = routing = False
    tool, x, y, skipped = None, None, None, 0

    for raw in Path(path).read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(";"):  # комментарии могут задавать формат чисел
            header.append(line)
            continue
        if line == "M48":
            in_header = True
            header.append(line)
            continue
        if line in ("%", "M95"):
            in_header = False
            continue
        if line.startswith("INCH") or line == "M72":
            inch = True
        if line == "G91" or re.match(r"R\d+", line):
            raise ValueError(f"{path}: относительные координаты и повторы R не поддерживаются")

        match = TOOL_DEF.match(line)
        if match:
            number = int(match.group(1))
            dias[number] = float(match.group(2))
            if not in_header:
                tool = number
            continue
        match = TOOL_SEL.match(line)
        if match:
            tool = int(match.group(1)) or None
            continue
        if in_header:
            header.append(line)
            continue

        if line.startswith(("G00", "M15")):
            routing = True
        elif line.startswith("G05"):
            routing = False

        mx, my = COORD_X.search(line), COORD_Y.search(line)
        if not (mx or my):
            continue
        # координаты модальные: отсутствующая берётся из предыдущей строки
        x = COORD_X.findall(line)[-1] if mx else x
        y = COORD_Y.findall(line)[-1] if my else y
        if routing or "G85" in line:
            skipped += 1
            continue
        if tool is not None:
            point = (f"X{x}" if x else "") + (f"Y{y}" if y else "")
            hits.setdefault(tool, []).append(point)

    if skipped:
        warnings.warn(f"Пазы (slots) не обрабатываются, пропущено строк: {skipped}")
    if inch:
        dias = {t: d * 25.4 for t, d in dias.items()}
    unknown = set(hits) - set(dias)
    if unknown:
        raise ValueError(f"{path}: нет диаметров для инструментов {sorted(unknown)}")
    if not hits:
        raise ValueError(f"{path}: отверстия не найдены")
    return header, dias, hits, inch


def to_mm(point, inch):
    """'X10.5Y-3.0' -> (10.5, -3.0) в мм."""
    mx, my = COORD_X.search(point), COORD_Y.search(point)
    if not (mx and my and "." in mx.group(1) and "." in my.group(1)):
        raise ValueError(f"Координата {point}: экспортируйте сверловку в десятичном формате")
    scale = 25.4 if inch else 1.0
    return float(mx.group(1)) * scale, float(my.group(1)) * scale


# ---------- контур из Gerber ----------

def arc_points(start, end, center, clockwise):
    r = math.dist(start, center)
    a0 = math.atan2(start[1] - center[1], start[0] - center[0])
    a1 = math.atan2(end[1] - center[1], end[0] - center[0])
    sweep = (a0 - a1 if clockwise else a1 - a0) % math.tau
    if sweep < 1e-9:
        sweep = math.tau
    # отклонение хорды от дуги не больше 0.005 мм
    n = max(8, math.ceil(sweep / (2 * math.acos(max(0.0, 1 - 0.005 / r)))))
    sign = -1 if clockwise else 1
    points = [(center[0] + r * math.cos(a0 + sign * sweep * i / n),
               center[1] + r * math.sin(a0 + sign * sweep * i / n)) for i in range(1, n)]
    return [start, *points, end]


def read_outline(path):
    """Отрезки и дуги из Gerber контура в виде списков точек (мм)."""
    text = Path(path).read_text(errors="replace")
    fmt = re.search(r"%FSLAX\d(\d)Y\d(\d)\*%", text)
    if not fmt:
        raise ValueError("Gerber: не найден формат координат (%FSLA...)")
    unit = 25.4 if "%MOIN" in text else 1.0
    scale = {"X": unit / 10 ** int(fmt.group(1)), "Y": unit / 10 ** int(fmt.group(2))}
    scale["I"], scale["J"] = scale["X"], scale["Y"]

    segments, pos, mode, op = [], (0.0, 0.0), 1, 2
    for token in re.sub(r"%.*?%", "", text, flags=re.S).split("*"):
        token = token.strip()
        if token.startswith("G04"):
            continue
        for g in map(int, re.findall(r"G(\d+)", token)):
            if g in (1, 2, 3):
                mode = g
            elif g == 74:
                raise ValueError("Gerber: режим дуг G74 не поддерживается")
        values = {k: int(v) * scale[k] for k, v in re.findall(r"([XYIJ])([+-]?\d+)", token)}
        d = re.search(r"D(\d+)", token)
        if d and int(d.group(1)) < 10:
            op = int(d.group(1))
        if not values:
            continue
        new = (values.get("X", pos[0]), values.get("Y", pos[1]))
        if op == 1:
            if mode == 1:
                if math.dist(pos, new) > 1e-6:
                    segments.append([pos, new])
            else:
                center = (pos[0] + values.get("I", 0), pos[1] + values.get("J", 0))
                segments.append(arc_points(pos, new, center, mode == 2))
        pos = new
    if not segments:
        raise ValueError("Gerber: в файле контура нет линий")
    return segments


def edges(rings):
    return [(ring[i], ring[i + 1]) for ring in rings for i in range(len(ring) - 1)]


def inside(point, segs):
    """Чётно-нечётное правило: True, если точка на материале платы."""
    x, y, result = point[0], point[1], False
    for (x1, y1), (x2, y2) in segs:
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            result = not result
    return result


def nearest_on(point, a, b):
    """(расстояние от точки до отрезка, положение проекции 0..1)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.dist(point, (a[0] + t * dx, a[1] + t * dy)), t


def area(ring):
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in edges([ring])) / 2


def build_board(segments, tol=0.01):
    """Замкнутые контуры: внешние по часовой стрелке, вырезы против."""
    rings, pool = [], list(segments)
    while pool:
        chain = list(pool.pop())
        while math.dist(chain[0], chain[-1]) > tol:
            for i, seg in enumerate(pool):
                if math.dist(chain[-1], seg[0]) <= tol:
                    chain += pool.pop(i)[1:]
                    break
                if math.dist(chain[-1], seg[-1]) <= tol:
                    chain += pool.pop(i)[::-1][1:]
                    break
            else:
                x, y = chain[-1]
                raise ValueError(f"Контур платы не замкнут около X{x:.3f} Y{y:.3f}")
        chain[-1] = chain[0]
        clean = [chain[0]]
        for point in chain[1:]:
            if math.dist(clean[-1], point) > 1e-4:
                clean.append(point)
        clean[-1] = chain[0]
        rings.append(clean)

    result = []
    for ring in rings:
        level = sum(inside(ring[0], edges([other])) for other in rings if other is not ring)
        clockwise = area(ring) < 0
        result.append(ring if clockwise == (level % 2 == 0) else ring[::-1])
    return result


def raw_offset(ring, r):
    """Смещение влево (от материала) с дугами на наружных углах, ещё с петлями."""
    step = 2 * math.acos(max(0.0, 1 - 0.002 / r))
    moved = []
    for a, b in edges([ring]):
        d = math.dist(a, b)
        nx, ny = -(b[1] - a[1]) / d * r, (b[0] - a[0]) / d * r
        moved.append(((a[0] + nx, a[1] + ny), (b[0] + nx, b[1] + ny), a, b))
    out = []
    for i, (p, q, a, b) in enumerate(moved):
        out.append((p, q))
        nxt_p, _, _, c = moved[(i + 1) % len(moved)]
        cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
        if cross < 0:  # наружный угол: обходим вершину по дуге
            a0 = math.atan2(q[1] - b[1], q[0] - b[0])
            a1 = math.atan2(nxt_p[1] - b[1], nxt_p[0] - b[0])
            sweep = (a0 - a1) % math.tau
            n = max(1, math.ceil(sweep / step))
            phi = sweep / n
            far = r / math.cos(phi / 2)  # касательная ломаная нигде не ближе r к углу
            points = [q] + [(b[0] + far * math.cos(a0 - phi * (k + 0.5)),
                             b[1] + far * math.sin(a0 - phi * (k + 0.5))) for k in range(n)] + [nxt_p]
            out += list(zip(points, points[1:]))
    return [(p, q) for p, q in out if math.dist(p, q) > 1e-7]


def offset_loops(rings, r, inverted=False):
    """Траектории центра фрезы на расстоянии r от контуров.

    inverted=True: материал платы снаружи контуров (обработка кармана).
    """
    raw = [seg for ring in rings for seg in raw_offset(ring, r)]
    cuts = [[0.0, 1.0] for _ in raw]
    boxes = [(min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1])) for p, q in raw]
    for i, (p, q) in enumerate(raw):
        for j in range(i + 1, len(raw)):
            a, b = boxes[i], boxes[j]
            if a[2] < b[0] - 1e-9 or b[2] < a[0] - 1e-9 or a[3] < b[1] - 1e-9 or b[3] < a[1] - 1e-9:
                continue
            u, v = raw[j]
            dx, dy, ex, ey = q[0] - p[0], q[1] - p[1], v[0] - u[0], v[1] - u[1]
            den = dx * ey - dy * ex
            if abs(den) < 1e-12:
                continue
            t = ((u[0] - p[0]) * ey - (u[1] - p[1]) * ex) / den
            w = ((u[0] - p[0]) * dy - (u[1] - p[1]) * dx) / den
            if -1e-9 <= t <= 1 + 1e-9 and -1e-9 <= w <= 1 + 1e-9:
                cuts[i].append(min(1.0, max(0.0, t)))
                cuts[j].append(min(1.0, max(0.0, w)))

    board = edges(rings)
    pieces = []
    for (p, q), ts in zip(raw, cuts):
        def at(t):
            return (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
        ts.sort()
        for t0, t1 in zip(ts, ts[1:]):
            start, end, mid = at(t0), at(t1), at((t0 + t1) / 2)
            if (math.dist(start, end) > 1e-6 and inside(mid, board) == inverted
                    and all(nearest_on(mid, a, b)[0] >= r - 1e-7 for a, b in board)):
                pieces.append((start, end))

    loops = []
    while pieces:
        start, end = pieces.pop()
        loop = [start, end]
        while math.dist(loop[-1], loop[0]) > 1e-4:
            i = min(range(len(pieces)), key=lambda k: math.dist(loop[-1], pieces[k][0]), default=None)
            if i is None or math.dist(loop[-1], pieces[i][0]) > 1e-4:
                raise ValueError("Не удалось построить траекторию контура: проверьте, нет ли "
                                 "пересечений в Gerber и щелей шириной ровно с фрезу")
            loop.append(pieces.pop(i)[1])
        loop[-1] = loop[0]
        if len(loop) > 3:
            loops.append(loop)

    def box_area(loop):
        xs, ys = zip(*loop)
        return (max(xs) - min(xs)) * (max(ys) - min(ys))
    return sorted(loops, key=box_area)  # сначала вырезы, пока плата держится крепко


def lengths(line):
    total = [0.0]
    for a, b in zip(line, line[1:]):
        total.append(total[-1] + math.dist(a, b))
    return total


def substring(line, start, end):
    """Участок ломаной между расстояниями start и end от её начала."""
    total = lengths(line)
    def at(s):
        for i in range(len(line) - 1):
            if total[i] <= s <= total[i + 1] and total[i + 1] > total[i]:
                t = (s - total[i]) / (total[i + 1] - total[i])
                a, b = line[i], line[i + 1]
                return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        return line[-1]
    return [at(start), *[p for p, s in zip(line, total) if start < s < end], at(end)]


def toolpaths(loop, tabs, gap, tool):
    """Делит траекторию на участки, оставляя перемычки посередине сторон."""
    total = lengths(loop)
    length = total[-1]
    width = gap + tool  # фреза съедает по радиусу с каждой стороны
    if not tabs or length < 2 * tabs * width:
        return [loop]
    xs, ys = zip(*loop)
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    mids = [(x0, (y0 + y1) / 2), (x1, (y0 + y1) / 2),
            ((x0 + x1) / 2, y0), ((x0 + x1) / 2, y1)][:tabs]
    marks = []
    for mid in mids:
        found = [(nearest_on(mid, a, b), i) for i, (a, b) in enumerate(edges([loop]))]
        (_, t), i = min(found)
        marks.append(total[i] + t * (total[i + 1] - total[i]))
    marks.sort()
    double = loop + loop[1:]
    parts = []
    for i, mark in enumerate(marks):
        following = marks[i + 1] if i + 1 < len(marks) else marks[0] + length
        if following - mark > width:
            parts.append(substring(double, mark + width / 2, following - width / 2))
    return parts


# ---------- G-code ----------

def depths(total, step):
    count = math.ceil(total / step - 1e-9)
    return [min(step * i, total) for i in range(1, count + 1)]


def nearest_order(holes):
    """Порядок обхода (диаметр, x, y): каждый раз ближайшее отверстие."""
    left, pos, result = list(holes), (0.0, 0.0), []
    while left:
        hole = min(left, key=lambda h: math.dist(pos, h[1:]))
        left.remove(hole)
        result.append(hole)
        pos = hole[1:]
    return result
