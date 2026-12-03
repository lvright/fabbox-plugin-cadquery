"""
Fabbox 阶段 B 的逐视图提取（图纸集 → 3D）。

对每个请求的图纸 PDF：

* 按零件轮廓线宽识别视图区域；
* 把每个视图裁成 PNG，便于 Agent 查看；
* 用图纸自身比例（标题栏比例，局部比例标注优先）把轮廓线段/圆/尺寸文本换算成毫米；
* 写出 <out>/views/<stem>.json 与 <out>/views/<stem>-vN.png。

对图纸目录只读。依赖 PDF 解析库（若调用方复用 drawing_set 的标题栏辅助还需要 pdfplumber；
fitz 为必需）
"""
import json
import os
import re
import sys
import traceback

MARKER = "FABBOX_DRAWINGVIEWS_RESULT "
NUMBER_RE = re.compile(r"R-[0-9A-Z]+(?:-[0-9A-Z]+)+")
SCALE_RE = re.compile(r"(?<!\d)(\d+)\s*:\s*(\d+(?:\.\d+)?)|(?<!\d)(\d+(?:\.\d+)?)\s*:\s*(\d+)(?!\d)")
DIM_RE = re.compile(r"^(?:[ØΦφ]|R|M)?\s*\d+(?:\.\d+)?(?:\s*[×xX*]\s*\d+(?:\.\d+)?)?(?:\s*±\s*\d+(?:\.\d+)?)?$")
MM_PER_PT = 25.4 / 72.0


def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def scale_real_per_paper(match):
    left = float(match.group(1) if match.group(1) is not None else match.group(3))
    right = float(match.group(2) if match.group(2) is not None else match.group(4))
    if left <= 0 or right <= 0:
        return None
    value = right / left  # 1:1.8 -> 每 paper mm 对应 1.8 真实 mm；2:1 -> 0.5
    if 0.02 <= value <= 50:
        return value
    return None


def title_scale(page):
    """
    从标题栏区域读取“每 paper mm 对应多少真实 mm”（兜底 1.0）
    """
    try:
        from drawing_set import title_block
        title = title_block(page)
        if title and title.get("primaryScale"):
            text = title["primaryScale"]["text"]
            match = SCALE_RE.search(text)
            if match:
                value = scale_real_per_paper(match)
                if value:
                    return value, text
    except Exception:
        pass
    return 1.0, "1:1"


def outline_width(page):
    widths = {}
    for drawing in page.get_drawings():
        width = round(float(drawing.get("width") or 0), 2)
        widths[width] = widths.get(width, 0) + 1
    plausible = [(width, count) for width, count in widths.items() if width >= 0.5]
    if not plausible:
        return None
    plausible.sort(key=lambda item: (item[1], item[0]), reverse=True)
    return plausible[0][0]


def detect_frame(page, width):
    """
    找出最大的轴对齐、轮廓线宽的矩形（图框）
    """
    W, H = page.rect.width, page.rect.height
    horizontals = []
    verticals = []
    for drawing in page.get_drawings():
        if round(float(drawing.get("width") or 0), 2) != width:
            continue
        for item in drawing.get("items") or []:
            if item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            dx = abs(p2.x - p1.x)
            dy = abs(p2.y - p1.y)
            if dy < 1.0 and dx > W * 0.4:
                horizontals.append((dx, min(p1.x, p2.x), max(p1.x, p2.x), p1.y))
            elif dx < 1.0 and dy > H * 0.25:
                verticals.append((dy, min(p1.y, p2.y), max(p1.y, p2.y), p1.x))
    if not horizontals or not verticals:
        return None
    horizontals.sort(reverse=True)
    verticals.sort(reverse=True)
    xs = [horizontals[0][1], horizontals[0][2], verticals[0][3]]
    ys = [horizontals[0][3], verticals[0][1], verticals[0][2]]
    return [min(xs), min(ys), max(xs), max(ys)]


def outline_segments(page, width, pad=6.0):
    """
    轮廓线宽线段的包围盒；排除图框与标题栏
    """
    W, H = page.rect.width, page.rect.height
    frame = detect_frame(page, width)
    title_zone = None
    if frame:
        fw = frame[2] - frame[0]
        fh = frame[3] - frame[1]
        title_zone = [frame[0] + fw * 0.55, frame[1] + fh * 0.85, frame[2], frame[3]]
    boxes = []
    for drawing in page.get_drawings():
        if round(float(drawing.get("width") or 0), 2) != width:
            continue
        for item in drawing.get("items") or []:
            kind = item[0]
            if kind == "l":
                p1, p2 = item[1], item[2]
                raw = [min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y)]
            elif kind == "c":
                points = [item[1], item[2], item[3], item[4]]
                xs = [point.x for point in points]
                ys = [point.y for point in points]
                raw = [min(xs), min(ys), max(xs), max(ys)]
            elif kind == "qu":
                quad = item[1]
                rect = getattr(quad, "rect", quad)
                raw = [rect.x0, rect.y0, rect.x1, rect.y1]
            else:
                continue
            width_pt = raw[2] - raw[0]
            height_pt = raw[3] - raw[1]
            if max(width_pt, height_pt) > min(W, H) * 0.7:
                continue
            if frame:
                margin = 4.0
                on_frame = (
                    abs(raw[0] - frame[0]) < margin or abs(raw[2] - frame[2]) < margin
                    or abs(raw[1] - frame[1]) < margin or abs(raw[3] - frame[3]) < margin
                )
                if on_frame:
                    continue
            if title_zone:
                cx = (raw[0] + raw[2]) / 2
                cy = (raw[1] + raw[3]) / 2
                if title_zone[0] <= cx <= title_zone[2] and title_zone[1] <= cy <= title_zone[3]:
                    continue
            boxes.append([raw[0] - pad, raw[1] - pad, raw[2] + pad, raw[3] + pad])
    return boxes


def view_boxes(page, width):
    boxes = outline_segments(page, width)
    if not boxes:
        return []
    # 大型 CAD 导出可能有数万条细小线段；限制规模，保持近似线性。
    if len(boxes) > 60000:
        boxes = boxes[:60000]
    parent = list(range(len(boxes)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    if len(boxes) <= 2500:
        # 中小图纸：bbox 重叠比端点匹配更能容忍圆角与小缺口。
        cell = 24.0
        buckets = {}
        for index, box in enumerate(boxes):
            for gx in range(int(box[0] // cell) - 1, int(box[2] // cell) + 2):
                for gy in range(int(box[1] // cell) - 1, int(box[3] // cell) + 2):
                    buckets.setdefault((gx, gy), []).append(index)
        for members in buckets.values():
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = boxes[members[i]], boxes[members[j]]
                    if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                        union(members[i], members[j])
    else:
        # 大型 CAD 导出：端点网格让复杂度接近线性，避免长图框/尺寸线造成的网格爆炸。
        cell = 12.0
        grid = {}
        for index, box in enumerate(boxes):
            for x, y in ((box[0], box[1]), (box[2], box[3])):
                key = (int(x // cell), int(y // cell))
                grid.setdefault(key, []).append(index)
        for members in grid.values():
            if len(members) < 2:
                continue
            first = members[0]
            for other in members[1:]:
                union(first, other)
    groups = {}
    for index in range(len(boxes)):
        groups.setdefault(find(index), []).append(boxes[index])
    W, H = page.rect.width, page.rect.height
    result = []
    for group in groups.values():
        x0 = min(box[0] for box in group) + 6
        y0 = min(box[1] for box in group) + 6
        x1 = max(box[2] for box in group) - 6
        y1 = max(box[3] for box in group) - 6
        if x1 - x0 < 12 or y1 - y0 < 12:
            continue
        area = (x1 - x0) * (y1 - y0)
        if area < 900 or len(group) < 12:
            continue
        if (x1 - x0) > W * 0.75 and (y1 - y0) > H * 0.55:
            continue
        result.append([x0, y0, x1, y1])
    result.sort(key=lambda box: (round(box[1] / 30), box[0]))
    return result


def intersect(a, b):
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None


def path_box(drawing):
    rect = drawing.get("rect")
    return [rect.x0, rect.y0, rect.x1, rect.y1] if rect else None


def point_mm(point, view, scale, flip_y=True):
    """
    把 PDF 点转换成视图局部毫米坐标（左上角为原点）
    """
    x = (point.x - view[0]) * MM_PER_PT * scale
    y = (point.y - view[1]) * MM_PER_PT * scale
    if flip_y:
        y = (view[3] - view[1]) * MM_PER_PT * scale - y
    return [round(x, 3), round(y, 3)]


def calibrate_sheet(page, outline_width_value, fallback):
    """
    由尺寸线标定“每 paper mm 对应多少真实 mm”，忽略图框/标题线
    """
    W, H = page.rect.width, page.rect.height
    frame = detect_frame(page, outline_width_value)
    title_zone = None
    if frame:
        fw = frame[2] - frame[0]
        fh = frame[3] - frame[1]
        title_zone = [frame[0] + fw * 0.55, frame[1] + fh * 0.80, frame[2], frame[3]]
    words = []
    try:
        for word in page.get_text("words"):
            words.append((word[0], word[1], word[2], word[3], clean(word[4])))
    except Exception:
        words = []
    samples = []
    for drawing in page.get_drawings():
        width = round(float(drawing.get("width") or 0), 2)
        if width <= 0 or width >= outline_width_value:
            continue
        for item in drawing.get("items") or []:
            if item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            dx = abs(p2.x - p1.x)
            dy = abs(p2.y - p1.y)
            horizontal = dy < 1.5 and dx > 20
            vertical = dx < 1.5 and dy > 20
            if not horizontal and not vertical:
                continue
            length_pt = dx if horizontal else dy
            min_x, max_x = min(p1.x, p2.x), max(p1.x, p2.x)
            min_y, max_y = min(p1.y, p2.y), max(p1.y, p2.y)
            if frame:
                on_frame = (
                    abs(min_x - frame[0]) < 5 or abs(max_x - frame[2]) < 5
                    or abs(min_y - frame[1]) < 5 or abs(max_y - frame[3]) < 5
                )
                if on_frame:
                    continue
            mid_x = (min_x + max_x) / 2
            mid_y = (min_y + max_y) / 2
            if title_zone and title_zone[0] <= mid_x <= title_zone[2] and title_zone[1] <= mid_y <= title_zone[3]:
                continue
            best = None
            for x0, y0, x1, y1, text in words:
                cx = (x0 + x1) / 2
                cy = (y0 + y1) / 2
                if horizontal:
                    if not (-14 <= cy - mid_y <= 2):
                        continue
                    if not (min_x - length_pt * 0.15 <= cx <= max_x + length_pt * 0.15):
                        continue
                else:
                    if not (-14 <= cx - mid_x <= 2):
                        continue
                    if not (min_y - length_pt * 0.15 <= cy <= max_y + length_pt * 0.15):
                        continue
                value = re.match(r"^(?:[ØΦφ]|R|M)?\s*(\d+(?:\.\d+)?)$", text)
                if value:
                    best = float(value.group(1))
                    break
            if best is None or length_pt < 15:
                continue
            factor = best / (length_pt * MM_PER_PT)
            if 0.5 <= factor <= 12:
                samples.append((factor, length_pt))
    if len(samples) < 3:
        return fallback, {"source": "title", "samples": len(samples), "factor": round(fallback, 4)}
    longest = max(length for _factor, length in samples)
    candidates = [factor for factor, length in samples if length >= longest * 0.6]
    candidates.sort()
    clusters = []
    for value in candidates:
        if clusters and abs(value - clusters[-1]["values"][-1]) <= clusters[-1]["values"][-1] * 0.05:
            clusters[-1]["values"].append(value)
        else:
            clusters.append({"values": [value]})
    clusters.sort(key=lambda cluster: len(cluster["values"]), reverse=True)
    best = clusters[0]["values"] if clusters else candidates
    factor = sorted(best)[len(best) // 2]
    # 尺寸线样本间一致性校验：簇中位数与全样本中位数偏差超过 35% 说明短尺寸线
    # 被误配到别的文本，此时回退标题栏比例，宁可保守也不放大出错误零件尺寸。
    all_sorted = sorted(factor_value for factor_value, _length in samples)
    overall = all_sorted[len(all_sorted) // 2]
    if overall > 0 and abs(factor - overall) / overall > 0.35:
        return fallback, {"source": "title", "samples": len(samples), "factor": round(fallback, 4), "rejected": round(factor, 4)}
    return factor, {"source": "dimension", "samples": len(samples), "longestPt": round(longest, 1), "factor": round(factor, 4)}


def collect_view(page, view, sheet_factor, outline_width_value):
    view_rect = view
    # 局部比例标注（如 2:1 的剖视）覆盖整张图的标定。
    local_scale = None
    try:
        for word in page.get_text("words"):
            x0, y0, x1, y1 = word[0], word[1], word[2], word[3]
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if not (view[0] - 4 <= cx <= view[2] + 4 and view[1] - 4 <= cy <= view[3] + 4):
                continue
            text = clean(word[4])
            match = SCALE_RE.search(text)
            if match and ":" in text:
                value = scale_real_per_paper(match)
                if value:
                    local_scale = (value, text)
                    break
    except Exception:
        local_scale = None
    scale = local_scale[0] if local_scale else sheet_factor
    segments = []
    circles = []
    for drawing in page.get_drawings():
        box = path_box(drawing)
        if not box:
            continue
        overlap = intersect(box, view_rect)
        if not overlap:
            # 零宽/零高的退化线段（纯竖直/水平长边在 PDF 里是单点宽度 rect）：
            # 面积重叠对它们恒为空，改用中心点落在扩展视图内判定，否则零件外框长边丢失。
            box_w = box[2] - box[0]
            box_h = box[3] - box[1]
            if box_w < 1e-6 or box_h < 1e-6:
                cx = (box[0] + box[2]) / 2
                cy = (box[1] + box[3]) / 2
                margin = 2.0
                if not (view_rect[0] - margin <= cx <= view_rect[2] + margin
                        and view_rect[1] - margin <= cy <= view_rect[3] + margin):
                    continue
            else:
                continue
        else:
            area = max(1e-6, (box[2] - box[0]) * (box[3] - box[1]))
            overlap_area = (overlap[2] - overlap[0]) * (overlap[3] - overlap[1])
            if overlap_area / area < 0.4:
                continue
        width = round(float(drawing.get("width") or 0), 2)
        items = drawing.get("items") or []
        for item in items:
            kind = item[0]
            if kind == "l":
                p1, p2 = item[1], item[2]
                segments.append({
                    "w": width,
                    "a": point_mm(p1, view, scale),
                    "b": point_mm(p2, view, scale),
                })
            elif kind == "c":
                points = [point_mm(item[index], view, scale) for index in (1, 2, 3, 4)]
                segments.append({"w": width, "bezier": points})
            elif kind == "qu":
                quad = item[1]
                rect = getattr(quad, "rect", quad)
                segments.append({
                    "w": width,
                    "rect": [
                        [round((rect.x0 - view[0]) * MM_PER_PT * scale, 3), round((rect.y0 - view[1]) * MM_PER_PT * scale, 3)],
                        [round((rect.x1 - view[0]) * MM_PER_PT * scale, 3), round((rect.y1 - view[1]) * MM_PER_PT * scale, 3)],
                    ],
                })
        # 圆的启发式：带曲线的近似方形闭合路径（孔通常画成圆）。
        if width == outline_width_value or (width and width >= 0.3):
            w = box[2] - box[0]
            h = box[3] - box[1]
            if w > 2 and h > 2 and abs(w - h) <= max(1.0, w * 0.12):
                has_curve = any(item[0] == "c" for item in items)
                if has_curve:
                    cx = (box[0] + box[2]) / 2
                    cy = (box[1] + box[3]) / 2
                    circles.append({
                        "center": point_mm(type("P", (), {"x": cx, "y": cy})(), view, scale),
                        "diameterMm": round(((w + h) / 2) * MM_PER_PT * scale, 3),
                        "width": width,
                    })
    # 按圆心/直径去重圆。
    unique = []
    seen = set()
    for circle in circles:
        key = (round(circle["center"][0], 1), round(circle["center"][1], 1), round(circle["diameterMm"], 1))
        if key in seen:
            continue
        seen.add(key)
        unique.append(circle)

    words = []
    try:
        raw_words = page.get_text("words")
    except Exception:
        raw_words = []
    for word in raw_words:
        x0, y0, x1, y1 = word[0], word[1], word[2], word[3]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if not (view[0] - 4 <= cx <= view[2] + 4 and view[1] - 4 <= cy <= view[3] + 4):
            continue
        text = clean(word[4])
        if not text:
            continue
        words.append({"text": text, "at": point_mm(type("P", (), {"x": cx, "y": cy})(), view, scale)})
    view_scale = scale
    return {
        "bboxPt": [round(value, 2) for value in view],
        "widthMm": round((view[2] - view[0]) * MM_PER_PT * view_scale, 2),
        "heightMm": round((view[3] - view[1]) * MM_PER_PT * view_scale, 2),
        "scale": local_scale[1] if local_scale else "sheet",
        "scaleRealPerPaper": view_scale,
        "segments": segments[:4000],
        "circleCandidates": unique[:200],
        "texts": words[:500],
    }


def page_scale_fallback(page):
    """
    从图纸上任意比例标注取兜底比例
    """
    try:
        text = page.get_text()
    except Exception:
        return None
    values = []
    for match in SCALE_RE.finditer(text):
        value = scale_real_per_paper(match)
        if value:
            values.append(value)
    if not values:
        return None
    values.sort()
    return values[len(values) // 2]


def refine_view_box(page, box, max_grow=0.55):
    """
    把聚类框扩展到附近其它线宽的线段（可见/隐藏轮廓）
    """
    W, H = page.rect.width, page.rect.height
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    if width <= 0 or height <= 0:
        return box
    margin_x = width * 0.35
    margin_y = height * 0.35
    expanded = [x0 - margin_x, y0 - margin_y, x1 + margin_x, y1 + margin_y]
    collected = [box]
    for drawing in page.get_drawings():
        weight = round(float(drawing.get("width") or 0), 2)
        if weight < 0.4:
            continue
        rect = drawing.get("rect")
        if not rect:
            continue
        if max(rect.width, rect.height) > min(W, H) * 0.7:
            continue
        if rect.x1 < expanded[0] or rect.x0 > expanded[2] or rect.y1 < expanded[1] or rect.y0 > expanded[3]:
            continue
        collected.append([rect.x0, rect.y0, rect.x1, rect.y1])
    if len(collected) <= 1:
        return box
    nx0 = min(item[0] for item in collected)
    ny0 = min(item[1] for item in collected)
    nx1 = max(item[2] for item in collected)
    ny1 = max(item[3] for item in collected)
    new_w = nx1 - nx0
    new_h = ny1 - ny0
    if new_w > width * (1 + max_grow) or new_h > height * (1 + max_grow):
        return box
    if new_w * new_h > width * height * 2.2:
        return box
    return [nx0, ny0, nx1, ny1]


def extract_file(path, out_dir, max_views=8):
    import fitz
    doc = fitz.open(path)
    page = doc[0]
    warnings = []
    title_factor, scale_text = title_scale(page)
    width = outline_width(page)
    # 尝试候选线宽；有些 CAD 导出会用另一种线宽画轮廓。
    widths = {}
    for drawing in page.get_drawings():
        weight = round(float(drawing.get("width") or 0), 2)
        if weight >= 0.4:
            widths[weight] = widths.get(weight, 0) + 1
    # 优先粗线：它们通常是零件轮廓；只有图框的线宽不会产生视图框，会落到下一个候选。
    thick = sorted(widths, reverse=True)
    ranked = [weight for weight, _count in sorted(widths.items(), key=lambda item: item[1], reverse=True)]
    candidates = thick[:4]
    if width not in candidates:
        candidates.append(width)
    candidates += [weight for weight in ranked if weight not in candidates][:2]
    results = []
    for candidate in candidates:
        candidate_boxes = view_boxes(page, candidate)
        if candidate_boxes:
            largest = max((box[2] - box[0]) * (box[3] - box[1]) for box in candidate_boxes)
            results.append((len(candidate_boxes), candidate, candidate_boxes, largest))
    boxes = []
    chosen = width
    W, H = page.rect.width, page.rect.height
    page_area = W * H
    primary = next((item for item in results if item[1] == width), None)
    plausible = [item for item in results if 2 <= item[0] <= 8]
    if primary and 2 <= primary[0] <= 8 and primary[3] / page_area >= 0.015:
        # 保留自然的（最常见的粗）轮廓线宽，除非更粗的线宽明确形成更大、未碎片的视图（有些导出会拆边）。
        thicker = [item for item in plausible if item[1] > width and item[3] > primary[3] * 1.2 and item[0] <= primary[0] + 1]
        if thicker:
            thicker.sort(key=lambda item: (item[3], item[1]), reverse=True)
            _count, chosen, boxes, _area = thicker[0]
        else:
            _count, chosen, boxes, _area = primary
    elif plausible:
        plausible.sort(key=lambda item: (item[3], item[1]), reverse=True)
        _count, chosen, boxes, _area = plausible[0]
    elif results:
        results.sort(key=lambda item: (item[3], item[1]), reverse=True)
        _count, chosen, boxes, _area = results[0]
    if not boxes and width:
        boxes = view_boxes(page, width)
        chosen = width
    if not boxes:
        frame = detect_frame(page, width)
        W, H = page.rect.width, page.rect.height
        if frame:
            boxes = [[frame[0] + 8, frame[1] + 8, frame[2] - 8, frame[3] - 8]]
        else:
            boxes = [[W * 0.05, H * 0.05, W * 0.95, H * 0.95]]
        warnings.append("未能自动切分视图，回退为整页内容区域")
    if chosen != width:
        warnings.append("轮廓线宽推断不一致：候选 " + str(chosen) + " / 原 " + str(width))
    sheet_factor, calibration = calibrate_sheet(page, chosen, title_factor)
    if calibration.get("source") == "title":
        fallback = page_scale_fallback(page)
        if fallback:
            sheet_factor = fallback
            calibration = {"source": "page-scale-label", "samples": 0, "factor": round(fallback, 4)}
            warnings.append("尺寸线校准样本不足，使用页面比例标注")
        else:
            warnings.append("比例校准置信度低，建议人工核对视图尺寸")
    boxes = boxes[:max_views]
    stem = re.sub(r"[^\w\u4e00-\u9fa5.-]+", "_", os.path.splitext(os.path.basename(path))[0])
    views = []
    for index, box in enumerate(boxes):
        view = collect_view(page, box, sheet_factor, width)
        view["index"] = index + 1
        view["png"] = stem + "-v" + str(index + 1) + ".png"
        # 按 2 倍裁切，便于检查。
        try:
            clip = fitz.Rect(box)
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=clip, alpha=False)
            pix.save(os.path.join(out_dir, view["png"]))
        except Exception:
            view["png"] = None
        views.append(view)
    payload = {
        "file": os.path.basename(path),
        "titleScale": scale_text,
        "outlineWidth": chosen,
        "sheetCalibration": calibration,
        "warnings": warnings,
        "viewCount": len(views),
        "views": views,
    }
    with open(os.path.join(out_dir, stem + ".json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
    doc.close()
    return payload


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: drawing_views.py <json-config>")
    config = json.loads(sys.argv[1])
    folder = config.get("path")
    output_dir = config.get("outputDir")
    files = config.get("files") or []
    if not folder or not os.path.isdir(folder):
        raise SystemExit("图纸目录不存在：" + str(folder))
    os.makedirs(output_dir, exist_ok=True)
    all_pdfs = sorted(name for name in os.listdir(folder) if name.lower().endswith(".pdf"))
    if files:
        wanted = set(files)
        targets = [name for name in all_pdfs if name in wanted or os.path.splitext(name)[0] in wanted]
    else:
        targets = all_pdfs
    results = []
    for name in targets:
        try:
            results.append(extract_file(os.path.join(folder, name), output_dir))
        except Exception as exc:
            results.append({"file": name, "error": str(exc)[:400]})
    print(MARKER + json.dumps({
        "ok": True,
        "outputDir": output_dir,
        "files": len(targets),
        "views": sum(item.get("viewCount", 0) for item in results if "error" not in item),
        "results": [{"file": item["file"], "views": item.get("viewCount", 0), "error": item.get("error")} for item in results],
    }, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=2)}, ensure_ascii=False))
        sys.exit(1)
