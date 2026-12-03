"""
PDF 矢量路径 / 文字 / 线宽的底层提取（PDF 解析库）。

本模块只做「忠实提取」，不做视图切分与比例校准：
* `page_primitives(page)` 返回路径、线段、贝塞尔、箭头、文字 span；
* 文字 glyph 路径（部分 EXB/CAXA 导出的文字被画成填充矩形）会被识别并剔除；
* 线宽单位保留 PDF pt，坐标保留 PDF pt（y 向下），上层模块负责换算 mm
"""
import math
import re
from collections import Counter, defaultdict

import numpy as np

MM_PER_PT = 25.4 / 72.0
PT_PER_MM = 72.0 / 25.4

SPACE_RE = re.compile(r"\s+")


def clean_text(value):
    return SPACE_RE.sub(" ", str(value or "")).strip()


def iou(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    area = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / area if area > 0 else 0.0


def rect_contains_point(rect, point, pad=0.0):
    return (rect[0] - pad) <= point[0] <= (rect[2] + pad) and (rect[1] - pad) <= point[1] <= (rect[3] + pad)


def rect_center(rect):
    return ((rect[0] + rect[2]) / 2.0, (rect[1] + rect[3]) / 2.0)


def rect_size(rect):
    return (rect[2] - rect[0], rect[3] - rect[1])


def rect_area(rect):
    w, h = rect_size(rect)
    return max(0.0, w) * max(0.0, h)


def rect_intersect(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


def union_rect(rects):
    rects = [r for r in rects if r]
    if not rects:
        return None
    return [min(r[0] for r in rects), min(r[1] for r in rects),
            max(r[2] for r in rects), max(r[3] for r in rects)]


def point_seg_distance(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    length2 = dx * dx + dy * dy
    if length2 <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / length2
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


# 文字

def extract_text_spans(page):
    """
    返回 span 级文字：text/bbox/size/dir/origin/block/line
    """
    spans = []
    data = page.get_text("dict")
    for block_index, block in enumerate(data.get("blocks") or []):
        if block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines") or []):
            direction = line.get("dir") or (1.0, 0.0)
            for span in line.get("spans") or []:
                text = (span.get("text") or "").strip()
                if not text:
                    continue
                bbox = span.get("bbox") or (0, 0, 0, 0)
                origin = span.get("origin") or ((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
                spans.append({
                    "text": text,
                    "bbox": [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])],
                    "size": round(float(span.get("size") or 0.0), 2),
                    "dir": (round(float(direction[0]), 4), round(float(direction[1]), 4)),
                    "origin": [round(float(origin[0]), 3), round(float(origin[1]), 3)],
                    "block": block_index,
                    "line": line_index,
                })
    return spans


def line_key(span):
    return (span["block"], span["line"])


def merge_text_labels(spans, max_gap_ratio=0.6, size_tol=0.45):
    """
    把同一行、同字号、相邻的 span 合并成标签（处理 "1.8" + ":1"、"--" 等切分）
    """
    groups = defaultdict(list)
    for span in spans:
        groups[line_key(span)].append(span)
    labels = []
    for _key, group in groups.items():
        group.sort(key=lambda s: s["bbox"][0])
        current = None
        for span in group:
            if current is None:
                current = dict(span)
                current["parts"] = [span["text"]]
                continue
            same_size = abs(span["size"] - current["size"]) <= size_tol
            same_dir = span["dir"] == current["dir"]
            gap = span["bbox"][0] - current["bbox"][2]
            limit = max(2.0, current["size"] * max_gap_ratio)
            if same_size and same_dir and -0.5 <= gap <= limit:
                current["text"] = (current["text"] + " " + span["text"]).strip()
                current["bbox"] = [min(current["bbox"][0], span["bbox"][0]),
                                   min(current["bbox"][1], span["bbox"][1]),
                                   max(current["bbox"][2], span["bbox"][2]),
                                   max(current["bbox"][3], span["bbox"][3])]
                current["parts"].append(span["text"])
            else:
                labels.append(current)
                current = dict(span)
                current["parts"] = [span["text"]]
        if current is not None:
            labels.append(current)
    labels.sort(key=lambda s: (round(s["bbox"][1], 1), s["bbox"][0]))
    return labels


# 路径 / 线段 / 箭头 / 贝塞尔圆

def path_bbox(path):
    rect = path.get("rect")
    if rect is None:
        return None
    try:
        return [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)]
    except AttributeError:
        try:
            return [float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])]
        except Exception:
            return None


def collect_item_points(items):
    points = []
    for item in items:
        kind = item[0]
        if kind == "l":
            points.append((item[1].x, item[1].y))
            points.append((item[2].x, item[2].y))
        elif kind == "c":
            for index in (1, 2, 3, 4):
                points.append((item[index].x, item[index].y))
        elif kind == "re":
            rect = item[1]
            points.extend([(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1)])
        elif kind == "qu":
            quad = item[1]
            points.extend([(quad.ul.x, quad.ul.y), (quad.ur.x, quad.ur.y),
                           (quad.lr.x, quad.lr.y), (quad.ll.x, quad.ll.y)])
    return points


def unique_points(points, tolerance=0.35):
    unique = []
    for x, y in points:
        found = False
        for point in unique:
            if abs(point[0] - x) <= tolerance and abs(point[1] - y) <= tolerance:
                found = True
                break
        if not found:
            unique.append((x, y))
    return unique


def arrow_from_path(bbox, points):
    """
    从填充小多边形推断箭头：返回 tip / direction / length(pt)
    """
    uniq = unique_points(points, 0.4)
    if len(uniq) < 3:
        return None
    cx = sum(p[0] for p in uniq) / len(uniq)
    cy = sum(p[1] for p in uniq) / len(uniq)
    # 三角形：顶点（到其它两点连线距离最大）
    if len(uniq) == 3:
        best = None
        for index in range(3):
            tip = uniq[index]
            a, b = uniq[(index + 1) % 3], uniq[(index + 2) % 3]
            distance = point_seg_distance(tip[0], tip[1], a[0], a[1], b[0], b[1])
            if best is None or distance > best[0]:
                best = (distance, tip, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
        if best is None or best[0] <= 0.2:
            return None
        _distance, tip, base = best
        length = math.hypot(tip[0] - base[0], tip[1] - base[1])
        if length <= 0.3 or length > 12:
            return None
        return {"tip": [round(tip[0], 3), round(tip[1], 3)],
                "dir": [round((tip[0] - base[0]) / length, 4), round((tip[1] - base[1]) / length, 4)],
                "lengthPt": round(length, 3)}
    # 实心箭头（4 点风筝形）：离质心最远的点当 tip
    tip = max(uniq, key=lambda p: math.hypot(p[0] - cx, p[1] - cy))
    length = math.hypot(tip[0] - cx, tip[1] - cy) * 1.35
    if length <= 0.3 or length > 14:
        return None
    return {"tip": [round(tip[0], 3), round(tip[1], 3)],
            "dir": [round((tip[0] - cx) / max(1e-6, math.hypot(tip[0] - cx, tip[1] - cy)), 4),
                    round((tip[1] - cy) / max(1e-6, math.hypot(tip[0] - cx, tip[1] - cy)), 4)],
            "lengthPt": round(length, 3)}


def flatten_bezier(p0, p1, p2, p3, steps):
    points = []
    for index in range(1, steps + 1):
        t = index / float(steps)
        mt = 1.0 - t
        x = mt ** 3 * p0[0] + 3 * mt ** 2 * t * p1[0] + 3 * mt * t ** 2 * p2[0] + t ** 3 * p3[0]
        y = mt ** 3 * p0[1] + 3 * mt ** 2 * t * p1[1] + 3 * mt * t ** 2 * p2[1] + t ** 3 * p3[1]
        points.append((x, y))
    return points


def fit_circle(points):
    """
    Taubin 圆拟合：返回 {cx, cy, r, rms, sweep} 或 None
    """
    pts = np.asarray(points, dtype=float)
    if len(pts) < 3:
        return None
    x = pts[:, 0]
    y = pts[:, 1]
    mx = float(x.mean())
    my = float(y.mean())
    u = x - mx
    v = y - my
    suu = float((u * u).sum())
    svv = float((v * v).sum())
    suv = float((u * v).sum())
    suuu = float((u * u * u).sum())
    svvv = float((v * v * v).sum())
    suvv = float((u * v * v).sum())
    svuu = float((v * u * u).sum())
    matrix = np.array([[suu, suv], [suv, svv]])
    rhs = np.array([0.5 * (suuu + suvv), 0.5 * (svvv + svuu)])
    try:
        uc, vc = np.linalg.solve(matrix, rhs)
    except np.linalg.LinAlgError:
        return None
    cx = float(uc + mx)
    cy = float(vc + my)
    radius = math.sqrt(float(uc * uc + vc * vc + (suu + svv) / len(pts)))
    if radius <= 0.05:
        return None
    residual = np.hypot(x - cx, y - cy) - radius
    rms = float(np.sqrt((residual ** 2).mean()))
    angles = np.arctan2(y - cy, x - cx)
    unwrapped = np.unwrap(angles)
    sweep = float(unwrapped.max() - unwrapped.min())
    return {"cx": cx, "cy": cy, "r": radius, "rms": rms, "sweep": sweep}


def page_primitives(page):
    """
    提取一页的全部矢量与文字原语（PDF pt 坐标，y 向下）
    """
    width, height = float(page.rect.width), float(page.rect.height)
    spans = extract_text_spans(page)
    labels = merge_text_labels(spans)
    span_rects = [span["bbox"] for span in spans]

    raw_paths = []
    for drawing in page.get_drawings():
        rect = path_bbox(drawing)
        items = drawing.get("items") or []
        if not items:
            continue
        path_type = drawing.get("type") or "s"
        width_pt = round(float(drawing.get("width") or 0.0), 3)
        fill = drawing.get("fill")
        raw_paths.append({
            "rect": rect,
            "width": width_pt,
            "type": path_type,
            "fill": bool(fill) if fill is not None else (path_type in ("f", "fs")),
            "items": items,
            "n": len(items),
        })

    # 1) 文字 glyph 路径识别：部分导出把文字画成填充矩形/笔画，必须从几何里剔除。
    glyph_flags = [False] * len(raw_paths)
    for index, path in enumerate(raw_paths):
        if not path["rect"] or "f" not in path["type"]:
            continue
        rect = path["rect"]
        if rect_area(rect) > 8000:
            continue
        points = collect_item_points(path["items"])
        if not points:
            continue
        inside = 0
        for px, py in points:
            for span_rect in span_rects:
                if rect_contains_point(span_rect, (px, py), pad=1.2):
                    inside += 1
                    break
        if inside >= max(1, int(len(points) * 0.6)):
            glyph_flags[index] = True
            continue
        center = rect_center(rect)
        for span_rect in span_rects:
            if rect_contains_point(span_rect, center, pad=0.8) and iou(rect, span_rect) > 0.35:
                glyph_flags[index] = True
                break

    # 2) 箭头识别（填充小多边形、非 glyph）。
    arrow_flags = [False] * len(raw_paths)
    arrows = []
    for index, path in enumerate(raw_paths):
        if glyph_flags[index] or not path["rect"] or "f" not in path["type"]:
            continue
        rect = path["rect"]
        w, h = rect_size(rect)
        if max(w, h) > 14 or max(w, h) < 1.2:
            continue
        if path["n"] > 6:
            continue
        if not all(item[0] in ("l", "re", "qu") for item in path["items"]):
            continue
        points = collect_item_points(path["items"])
        arrow = arrow_from_path(rect, points)
        if arrow:
            arrow_flags[index] = True
            arrow.update({"width": path["width"], "bbox": [round(v, 3) for v in rect]})
            arrows.append(arrow)

    segments = []
    beziers = []
    rects = []
    fills = []
    circles_native = []
    for index, path in enumerate(raw_paths):
        if glyph_flags[index] or arrow_flags[index]:
            continue
        width_pt = path["width"]
        stroke_like = "s" in path["type"]
        fill_like = "f" in path["type"]
        rect = path["rect"]
        if rect is None:
            continue
        points = []
        closed = False
        for item in path["items"]:
            kind = item[0]
            if kind == "l":
                p1 = (item[1].x, item[1].y)
                p2 = (item[2].x, item[2].y)
                if stroke_like:
                    segments.append({"x1": round(p1[0], 4), "y1": round(p1[1], 4),
                                     "x2": round(p2[0], 4), "y2": round(p2[1], 4),
                                     "w": width_pt, "src": "line"})
                points.extend([p1, p2])
            elif kind == "re":
                local = item[1]
                corners = [(local.x0, local.y0), (local.x1, local.y0), (local.x1, local.y1), (local.x0, local.y1)]
                rects.append({"rect": [round(local.x0, 4), round(local.y0, 4),
                                       round(local.x1, 4), round(local.y1, 4)],
                              "w": width_pt, "filled": fill_like})
                if stroke_like:
                    for offset in range(4):
                        a = corners[offset]
                        b = corners[(offset + 1) % 4]
                        segments.append({"x1": round(a[0], 4), "y1": round(a[1], 4),
                                         "x2": round(b[0], 4), "y2": round(b[1], 4),
                                         "w": width_pt, "src": "rect"})
                points.extend(corners)
                closed = True
            elif kind == "qu":
                quad = item[1]
                corners = [(quad.ul.x, quad.ul.y), (quad.ur.x, quad.ur.y),
                           (quad.lr.x, quad.lr.y), (quad.ll.x, quad.ll.y)]
                if stroke_like:
                    for offset in range(4):
                        a = corners[offset]
                        b = corners[(offset + 1) % 4]
                        segments.append({"x1": round(a[0], 4), "y1": round(a[1], 4),
                                         "x2": round(b[0], 4), "y2": round(b[1], 4),
                                         "w": width_pt, "src": "quad"})
                points.extend(corners)
                closed = True
            elif kind == "c":
                p0 = (item[1].x, item[1].y)
                p1 = (item[2].x, item[2].y)
                p2 = (item[3].x, item[3].y)
                p3 = (item[4].x, item[4].y)
                samples = flatten_bezier(p0, p1, p2, p3, 12)
                sampled_path = [p0] + samples
                beziers.append({"p0": [round(v, 4) for v in p0], "p1": [round(v, 4) for v in p1],
                                "p2": [round(v, 4) for v in p2], "p3": [round(v, 4) for v in p3],
                                "w": width_pt, "stroke": stroke_like, "closed": path["type"] == "s" and False})
                if stroke_like:
                    previous = sampled_path[0]
                    for point in sampled_path[1:]:
                        segments.append({"x1": round(previous[0], 4), "y1": round(previous[1], 4),
                                         "x2": round(point[0], 4), "y2": round(point[1], 4),
                                         "w": width_pt, "src": "bezier"})
                        previous = point
                points.extend(sampled_path)
        if fill_like and not stroke_like and len(points) >= 3:
            fills.append({"points": [[round(p[0], 3), round(p[1], 3)] for p in points],
                          "w": width_pt, "bbox": [round(v, 3) for v in rect]})
        # 整条路径由曲线组成且首尾相接 → 圆/圆弧候选
        kinds = [item[0] for item in path["items"]]
        if kinds and all(kind == "c" for kind in kinds):
            fit = fit_circle(points)
            if fit and fit["rms"] <= max(0.15, fit["r"] * 0.012):
                start = points[0]
                end = points[-1]
                closed = math.hypot(start[0] - end[0], start[1] - end[1]) < max(0.4, fit["r"] * 0.03)
                circles_native.append({
                    "cx": round(fit["cx"], 3), "cy": round(fit["cy"], 3),
                    "r": round(fit["r"], 3), "rms": round(fit["rms"], 3),
                    "closed": bool(closed), "sweepDeg": round(math.degrees(fit["sweep"]), 1),
                    "w": width_pt,
                })

    widths = Counter(round(segment["w"], 3) for segment in segments)
    return {
        "widthPt": width,
        "heightPt": height,
        "widthMm": width * MM_PER_PT,
        "heightMm": height * MM_PER_PT,
        "spans": spans,
        "labels": labels,
        "segments": segments,
        "beziers": beziers,
        "rects": rects,
        "fills": fills,
        "arrows": arrows,
        "nativeCircles": circles_native,
        "glyphPathCount": sum(1 for flag in glyph_flags if flag),
        "arrowPathCount": len(arrows),
        "widthHistogram": {str(key): count for key, count in sorted(widths.items())},
    }


def segment_length(segment):
    return math.hypot(segment["x2"] - segment["x1"], segment["y2"] - segment["y1"])


def segment_angle(segment):
    return math.atan2(segment["y2"] - segment["y1"], segment["x2"] - segment["x1"])


if __name__ == "__main__":
    import json
    import sys
    import fitz

    if len(sys.argv) < 2:
        raise SystemExit("usage: pdfgeom.py <pdf> [page]")
    page_no = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    document = fitz.open(sys.argv[1])
    prims = page_primitives(document[page_no])
    prims.pop("spans")
    print(json.dumps({"widthHistogram": prims["widthHistogram"],
                      "segments": len(prims["segments"]),
                      "beziers": len(prims["beziers"]),
                      "rects": len(prims["rects"]),
                      "fills": len(prims["fills"]),
                      "arrows": len(prims["arrows"]),
                      "nativeCircles": len(prims["nativeCircles"]),
                      "glyphPaths": prims["glyphPathCount"],
                      "labels": len(prims["labels"])}, ensure_ascii=False, indent=1))
    for label in prims["labels"][:40]:
        print([round(v, 1) for v in label["bbox"]], round(label["size"], 1), label["dir"], repr(label["text"]))
