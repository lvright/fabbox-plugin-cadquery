"""
图纸集流水线的 DWG/DXF 前端（Fabbox，通用）。

需要时用 LibreDWG 的 dwg2dxf 把 DWG 转成 DXF，再用 DXF 解析库 读取 DXF，输出与
drawing_views_extract 相同的视图级 JSON：视图包围盒（mm）、比例标定、尺寸与文本。

图纸单位优先取 $INSUNITS；否则用 DXF DIMENSION 的测量值与其几何长度反推比例。
DWG 转换是尽力而为：完整导出无法被 DXF 解析库 读取时，退回 `dwg2dxf -m`（仅实体的最小 DXF）
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

MARKER = "FABBOX_DXF_RESULT "
UNIT_TO_MM = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 10: 914.4}


def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def plain_text(value):
    text = str(value or "")
    text = re.sub(r"\\P", " ", text)
    text = re.sub(r"\\[A-Za-z][^;]*;", "", text)
    text = re.sub(r"\{[^{}]*\}", "", text)
    return clean(text.replace("%%d", "°").replace("%%D", "°"))


def convert_dwg(source, workdir):
    """
    DWG -> DXF 程序化转换（ODA headless 优先；LibreDWG 仅在通过质量门禁时可用）。

    不再静默回退到“摊平/丢块”的 minimal DXF：转换质量不达标时明确失败，提示安装 ODA 或提供
    CAD 导出的 DXF，避免用损坏数据继续做 3D
    """
    from dwg_convert import convert as smart_convert
    allow_lossy = os.environ.get("FABBOX_DWG_ALLOW_LOSSY", "").strip() in ("1", "true", "yes")
    result = smart_convert(source, workdir, allow_lossy=allow_lossy)
    if result.get("ok"):
        warnings = list(result.get("warnings") or [])
        if result.get("converter") != "oda":
            warnings.append("当前使用 LibreDWG 转换；若要完整块/属性/布局，请安装 ODA File Converter")
        return result["dxf"], warnings, True
    details = []
    for attempt in result.get("attempts") or []:
        details.append("%s: %s" % (attempt.get("converter"), str(attempt.get("error"))[:160]))
    if result.get("validation"):
        details.append("校验错误：" + "；".join(result["validation"].get("errors") or [])[:300])
    raise RuntimeError(
        "DWG 转换未通过质量门禁（块/属性/布局/范围丢失），不能继续做 3D/澄清。"
        "请安装 ODA File Converter（程序化 headless，无需打开 CAD；插件会自动调用），"
        "或提供 CAD 导出的 DXF。详情：" + " | ".join(details[-3:])
    )


def bulge_points(start, end, bulge):
    """
    把带 bulge 的圆弧段采样成折线（含起止点）
    """
    ax, ay = float(start[0]), float(start[1])
    bx, by = float(end[0]), float(end[1])
    if abs(float(bulge or 0)) < 1e-9 or math.hypot(bx - ax, by - ay) <= 1e-12:
        return [(ax, ay), (bx, by)]
    try:
        from ezdxf.math import bulge_to_arc
        center, start_angle, end_angle, radius = bulge_to_arc((ax, ay), (bx, by), float(bulge))
    except Exception:
        return [(ax, ay), (bx, by)]
    if radius <= 0:
        return [(ax, ay), (bx, by)]
    sweep = end_angle - start_angle
    while sweep <= 0:
        sweep += 2 * math.pi
    steps = max(4, int(abs(sweep) / (math.pi / 16.0)))
    return [
        (center[0] + radius * math.cos(start_angle + sweep * index / steps),
         center[1] + radius * math.sin(start_angle + sweep * index / steps))
        for index in range(steps + 1)
    ]


def polyline_points(vertices, closed):
    """
    [(x, y, bulge)] -> 展开圆弧后的折线点
    """
    if not vertices:
        return []
    count = len(vertices)
    points = [(float(vertices[0][0]), float(vertices[0][1]), 0.0)]
    for index, (x, y, bulge) in enumerate(vertices):
        if index + 1 < count:
            nx, ny = float(vertices[index + 1][0]), float(vertices[index + 1][1])
        elif closed and count >= 2:
            nx, ny = float(vertices[0][0]), float(vertices[0][1])
        else:
            break
        if abs(float(bulge or 0)) > 1e-9:
            arc = bulge_points((float(x), float(y)), (nx, ny), bulge)
            points.extend((px, py, 0.0) for px, py in arc[1:])
        elif index + 1 < count:
            points.append((nx, ny, 0.0))
    return points


def entity_points(entity):
    kind = entity.dxftype()
    points = []
    try:
        if kind == "LINE":
            points = [entity.dxf.start, entity.dxf.end]
        elif kind == "LWPOLYLINE":
            points = polyline_points(list(entity.get_points("xyb")), bool(entity.closed))
        elif kind == "POLYLINE":
            points = polyline_points([
                (vertex.dxf.location.x, vertex.dxf.location.y, getattr(vertex.dxf, "bulge", 0.0))
                for vertex in entity.vertices
            ], bool(entity.is_closed))
        elif kind == "CIRCLE":
            center, radius = entity.dxf.center, entity.dxf.radius
            # 25 点：末点回到起点，栅格描边时才会闭合
            for index in range(25):
                angle = 2 * math.pi * index / 24
                points.append((center.x + radius * math.cos(angle), center.y + radius * math.sin(angle), center.z))
        elif kind == "ARC":
            center, radius = entity.dxf.center, entity.dxf.radius
            start, end = math.radians(entity.dxf.start_angle), math.radians(entity.dxf.end_angle)
            sweep = (end - start) % (2 * math.pi)
            samples = max(6, int(abs(sweep) / (math.pi / 8)))
            for index in range(samples + 1):
                angle = start + sweep * index / samples
                points.append((center.x + radius * math.cos(angle), center.y + radius * math.sin(angle), center.z))
        elif kind == "ELLIPSE":
            center = entity.dxf.center
            major = entity.dxf.major_axis
            ratio = entity.dxf.ratio
            for index in range(25):
                angle = 2 * math.pi * index / 24
                x = center.x + major.x * math.cos(angle) - major.y * ratio * math.sin(angle)
                y = center.y + major.y * math.cos(angle) + major.x * ratio * math.sin(angle)
                points.append((x, y, center.z))
        elif kind == "SPLINE":
            points = list(entity.flattening(0.2))
        elif kind == "LEADER":
            points = list(entity.vertices)
    except Exception:
        return []
    return [(float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0) for p in points]


def entity_box(points):
    if not points:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def hatch_region(entity):
    """
    HATCH 边界 -> 世界坐标面域（外边界 − 孤岛），用于剖面/厚度语义
    """
    try:
        import ezdxf.path
        sub_paths = list(ezdxf.path.from_hatch(entity))
    except Exception:
        return None
    polygons = []
    for path in sub_paths:
        points = [(float(point[0]), float(point[1])) for point in path.flattening(0.2)]
        if len(points) >= 2 and points[0] == points[-1]:
            points = points[:-1]
        if len(points) >= 3:
            polygons.append(points)
    if not polygons:
        return None

    def signed_area(polygon):
        total = 0.0
        for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
            total += x1 * y2 - x2 * y1
        return total / 2.0

    outer = polygons[0]
    outer_area = abs(signed_area(outer))
    if outer_area <= 0:
        return None
    hole_area = sum(abs(signed_area(polygon)) for polygon in polygons[1:])
    perimeter = sum(
        math.hypot(x2 - x1, y2 - y1)
        for (x1, y1), (x2, y2) in zip(outer, outer[1:] + outer[:1])
    )
    return {
        "pointsUnit": outer,
        "areaUnit2": max(outer_area - hole_area, 0.0),
        "perimeterUnit": perimeter,
        "pattern": str(getattr(entity.dxf, "pattern_name", "") or ""),
        "solid": bool(getattr(entity.dxf, "solid_fill", 0)),
        "layer": str(getattr(entity.dxf, "layer", "") or ""),
    }


def load_dxf(path):
    import ezdxf
    doc = ezdxf.readfile(path)
    return doc


def fit_circle_points(points):
    import numpy as np
    if len(points) < 6:
        return None
    matrix = np.array([[2 * x, 2 * y, 1] for x, y in points], dtype=float)
    values = np.array([x * x + y * y for x, y in points], dtype=float)
    try:
        (cx, cy, c), *_ = np.linalg.lstsq(matrix, values, rcond=None)
    except Exception:
        return None
    radius = math.sqrt(max(0.0, c + cx * cx + cy * cy))
    if radius <= 0:
        return None
    error = math.sqrt(sum((math.hypot(x - cx, y - cy) - radius) ** 2 for x, y in points) / len(points))
    return cx, cy, radius, error


def loop_circle_candidates(geometry, factor):
    """
    从线段/多段线链重建闭合环；返回圆与环
    """
    try:
        import networkx as nx
    except Exception:
        return [], [], "未安装 networkx，跳过折线链圆拟合"
    graph = nx.Graph()
    for item in geometry:
        if item["kind"] == "CIRCLE":
            continue
        points = item["points"]
        rounded = [(round(point[0], 1), round(point[1], 1)) for point in points]
        for a, b in zip(rounded, rounded[1:]):
            if a != b:
                graph.add_edge(a, b)
    candidates = []
    loops = []
    for cycle in nx.cycle_basis(graph):
        points = list(cycle)
        if len(points) < 6 or len(points) > 160:
            continue
        fit = fit_circle_points(points)
        if fit is None:
            continue
        cx, cy, radius, error = fit
        if radius <= 0 or error / radius > 0.03:
            continue
        area = 0.0
        for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
            area += x1 * y2 - x2 * y1
        area = abs(area) / 2
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        loops.append({
            "points": points,
            "area": area,
            "bbox": (min(xs), min(ys), max(xs), max(ys)),
            "pointsCount": len(points),
        })
        if radius <= 0:
            continue
        ratio = area / (math.pi * radius * radius) if radius > 0 else 0
        if ratio < 0.6:
            continue
        candidates.append({
            "xUnit": round(cx, 4),
            "yUnit": round(cy, 4),
            "x": round(cx * factor, 3),
            "y": round(cy * factor, 3),
            "radius": round(radius * factor, 3),
            "diameter": round(radius * 2 * factor, 3),
            "areaMm2": round(area * factor * factor, 3),
            "residual": round(error, 4),
            "points": len(points),
            "confidence": "high" if error / radius < 0.01 else "medium",
            "source": "loop-fit",
        })
    # 合并几乎重合的圆
    unique = []
    for candidate in sorted(candidates, key=lambda item: item["diameter"], reverse=True):
        if any(abs(candidate["x"] - other["x"]) < 0.3 and abs(candidate["y"] - other["y"]) < 0.3 and abs(candidate["diameter"] - other["diameter"]) < 0.3 for other in unique):
            continue
        unique.append(candidate)
    return unique, loops, ""


def convex_hull(points):
    """
    二维点的单调链凸包
    """
    pts = sorted(set((round(float(x), 4), round(float(y), 4)) for x, y in points))
    if len(pts) <= 2:
        return pts
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower = []
    for point in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    upper = []
    for point in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return lower[:-1] + upper[:-1]


def internal_pockets(loops, silhouette_points, x0, y0, x1, y1, factor):
    """
    完全落在外轮廓内的闭合环 -> 型腔/切口多边形
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    width_mm = (x1 - x0) * factor
    height_mm = (y1 - y0) * factor
    if width_mm <= 0 or height_mm <= 0 or not silhouette_points:
        return []
    scale = 4.0
    pad = 3
    width_px = max(8, int(round(width_mm * scale))) + 2 * pad
    height_px = max(8, int(round(height_mm * scale))) + 2 * pad
    canvas = np.zeros((height_px, width_px), dtype=np.uint8)
    outer = np.array([[int(round(px * scale)) + pad, int(round(py * scale)) + pad] for px, py in silhouette_points], dtype=np.int32)
    cv2.fillPoly(canvas, [outer], 255)
    contours, _hierarchy = cv2.findContours(canvas, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return []
    outer_contour = max(contours, key=cv2.contourArea)
    outer_area = cv2.contourArea(outer_contour) / (scale * scale)
    pockets = []
    for loop in loops:
        # 圆环交给圆分类器处理，不要当作型腔
        raw_points = loop["points"]
        fit = fit_circle_points(raw_points)
        if fit is not None:
            _cx, _cy, _radius, _error = fit
            if _radius > 0 and _error / _radius < 0.03:
                loop_area = 0.0
                for (ax, ay), (bx, by) in zip(raw_points, raw_points[1:] + raw_points[:1]):
                    loop_area += ax * by - bx * ay
                loop_area = abs(loop_area) / 2
                if loop_area / (math.pi * _radius * _radius) > 0.6:
                    continue
        points = [[(x - x0) * factor, (y1 - y) * factor] for x, y in loop["points"]]
        area = 0.0
        for (x1v, y1v), (x2v, y2v) in zip(points, points[1:] + points[:1]):
            area += x1v * y2v - x2v * y1v
        area = abs(area) / 2
        if area < max(3.0, outer_area * 0.01) or area > outer_area * 0.55:
            continue
        min_distance = 1e9
        inside = True
        for px, py in points:
            distance = cv2.pointPolygonTest(outer_contour, (px * scale + pad, py * scale + pad), True) / scale
            if distance < 0:
                inside = False
                break
            min_distance = min(min_distance, distance)
        if not inside or min_distance < 1.5:
            continue
        approx = cv2.approxPolyDP(np.array([[int(round(px * scale)) + pad, int(round(py * scale)) + pad] for px, py in points], dtype=np.int32), max(0.3, 0.004 * len(points)), True)
        polygon = [[round((px - pad) / scale, 3), round((py - pad) / scale, 3)] for px, py in approx.reshape(-1, 2)]
        if len(polygon) >= 3:
            pockets.append({"pointsMm": polygon, "areaMm2": round(area, 3), "source": "inner-loop"})
    return pockets


def raster_profile_holes(points_list, x0, y0, x1, y1, factor):
    """
    栅格化边缘；返回外轮廓与内部封闭空腔（孔/型腔）
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return None, []
    width_mm = (x1 - x0) * factor
    height_mm = (y1 - y0) * factor
    if width_mm <= 0 or height_mm <= 0:
        return None, []
    scale = min(6.0, max(1.0, 1600.0 / max(width_mm, height_mm)))
    pad = 3  # 留边：外形紧贴视图边界时，描边/膨胀不会被画布裁掉
    px_w = max(8, int(round(width_mm * scale))) + 2 * pad
    px_h = max(8, int(round(height_mm * scale))) + 2 * pad
    mask = np.zeros((px_h, px_w), dtype=np.uint8)
    for points in points_list:
        pixels = []
        for point in points:
            x, y = float(point[0]), float(point[1])
            pixels.append([
                int(round((x - x0) * factor * scale)) + pad,
                int(round((y1 - y) * factor * scale)) + pad,
            ])
        if len(pixels) >= 2:
            cv2.polylines(mask, [np.array(pixels, dtype=np.int32)], False, 255, 1)
    # 细缝已由端点吸附消除，这里只做 1px 闭运算兜底，避免形态学操作放大轮廓
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=1)
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if not contours or hierarchy is None:
        return None, []
    external = [(index, contour) for index, contour in enumerate(contours) if hierarchy[0][index][3] == -1]
    if not external:
        return None, []
    outer_index, outer_contour = max(external, key=lambda item: cv2.contourArea(item[1]))
    outer_area = cv2.contourArea(outer_contour)
    if outer_area < 20:
        return None, []
    outer_perimeter = cv2.arcLength(outer_contour, True)
    outer_approx = cv2.approxPolyDP(outer_contour, max(0.4, outer_perimeter * 0.0025), True)
    outer_points = [[round((px - pad) / scale, 3), round((px_h - pad - py) / scale, 3)] for px, py in outer_approx.reshape(-1, 2)]
    holes = []
    for index, contour in enumerate(contours):
        if hierarchy[0][index][3] != outer_index:
            continue
        area = cv2.contourArea(contour)
        if area < outer_area * 0.003 or area > outer_area * 0.7:
            continue
        perimeter = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, max(0.4, perimeter * 0.003), True)
        polygon = [[round((px - pad) / scale, 3), round((px_h - pad - py) / scale, 3)] for px, py in approx.reshape(-1, 2)]
        if len(polygon) >= 3:
            holes.append({"pointsMm": polygon, "areaMm2": round(area / (scale * scale), 3), "source": "raster-hole"})
    holes.sort(key=lambda item: item["areaMm2"], reverse=True)
    return outer_points, holes


def cluster_endpoint(points, tolerance):
    """
    端点按容差聚簇（网格 + 并查集）。返回 (cluster_of, centers)
    """
    parent = list(range(len(points)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    cell = max(tolerance, 1e-9)
    grid = {}
    for index, (x, y) in enumerate(points):
        gx, gy = int(round(x / cell)), int(round(y / cell))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in grid.get((gx + dx, gy + dy), ()):
                    ox, oy = points[other]
                    if math.hypot(x - ox, y - oy) <= tolerance:
                        root_a, root_b = find(index), find(other)
                        if root_a != root_b:
                            parent[root_b] = root_a
        grid.setdefault((gx, gy), []).append(index)

    groups = {}
    for index in range(len(points)):
        groups.setdefault(find(index), []).append(index)
    cluster_of = [0] * len(points)
    centers = {}
    for root, members in groups.items():
        centers[root] = (
            sum(points[index][0] for index in members) / len(members),
            sum(points[index][1] for index in members) / len(members),
        )
        for index in members:
            cluster_of[index] = root
    return cluster_of, centers


def snap_point_lists(point_lists, tolerance):
    """
    把各段折线首尾端点按容差吸附，栅格化前消掉细缝（避免用膨胀补缝）
    """
    entries = []
    for list_index, points in enumerate(point_lists):
        if len(points) < 2:
            continue
        entries.append((list_index, 0, (float(points[0][0]), float(points[0][1]))))
        entries.append((list_index, len(points) - 1, (float(points[-1][0]), float(points[-1][1]))))
    if not entries:
        return point_lists
    cluster_of, centers = cluster_endpoint([entry[2] for entry in entries], tolerance)
    result = [[(float(point[0]), float(point[1])) for point in points] for points in point_lists]
    for index, (list_index, point_index, _point) in enumerate(entries):
        result[list_index][point_index] = centers[cluster_of[index]]
    return result


def geometry_edges(items):
    """
    把几何实体摊平成线段对；闭合多段线补首尾边。圆不参与（无端点可串）
    """
    edges = []
    for item in items:
        if item["kind"] == "CIRCLE":
            continue
        points = [(float(point[0]), float(point[1])) for point in item["points"]]
        if len(points) < 2:
            continue
        pairs = list(zip(points, points[1:]))
        if item.get("closed") and len(points) >= 3:
            pairs.append((points[-1], points[0]))
        edges.extend(pair for pair in pairs if pair[0] != pair[1])
    return edges


def segment_intersection(a1, a2, b1, b2, tolerance):
    """
    两条线段的真交点（不含端点接触与共线重叠）
    """
    dax, day = a2[0] - a1[0], a2[1] - a1[1]
    dbx, dby = b2[0] - b1[0], b2[1] - b1[1]
    denom = dax * dby - day * dbx
    if abs(denom) < 1e-12:
        return None
    t = ((b1[0] - a1[0]) * dby - (b1[1] - a1[1]) * dbx) / denom
    u = ((b1[0] - a1[0]) * day - (b1[1] - a1[1]) * dax) / denom
    if not (0.0 < t < 1.0 and 0.0 < u < 1.0):
        return None
    x = a1[0] + t * dax
    y = a1[1] + t * day
    for point in (a1, a2, b1, b2):
        if math.hypot(x - point[0], y - point[1]) <= tolerance:
            return None
    return (x, y), (t, u)


def split_self_intersections(edges, tolerance):
    """
    在真交点处切分线段，修复自交/端点过冲导致的线框。

    过冲（两条线互相穿过）和蝴蝶结自交都会在交点新增节点，之后才能
    用图找环恢复出（子）闭合环；共线重叠与端点接触不切
    """
    if len(edges) < 2 or len(edges) > 3000:
        return edges
    xs = [point[0] for edge in edges for point in edge]
    ys = [point[1] for edge in edges for point in edge]
    span = max(max(xs) - min(xs), max(ys) - min(ys), tolerance, 1e-9)
    cell = max(span / max(1.0, math.sqrt(len(edges) * 2.0)), tolerance * 50.0)
    grid = {}
    for index, (a, b) in enumerate(edges):
        min_x, max_x = min(a[0], b[0]), max(a[0], b[0])
        min_y, max_y = min(a[1], b[1]), max(a[1], b[1])
        for gx in range(int(math.floor(min_x / cell)), int(math.floor(max_x / cell)) + 1):
            for gy in range(int(math.floor(min_y / cell)), int(math.floor(max_y / cell)) + 1):
                grid.setdefault((gx, gy), []).append(index)
    splits = {}
    checked = set()
    for bucket in grid.values():
        for first in range(len(bucket)):
            for second in range(first + 1, len(bucket)):
                key = (bucket[first], bucket[second]) if bucket[first] < bucket[second] else (bucket[second], bucket[first])
                if key in checked:
                    continue
                checked.add(key)
                edge_a, edge_b = edges[key[0]], edges[key[1]]
                hit = segment_intersection(edge_a[0], edge_a[1], edge_b[0], edge_b[1], tolerance)
                if hit is None:
                    continue
                point, (t, u) = hit
                splits.setdefault(key[0], []).append((t, point))
                splits.setdefault(key[1], []).append((u, point))
    if not splits:
        return edges
    result = []
    for index, (a, b) in enumerate(edges):
        cuts = sorted(splits.get(index, ()), key=lambda item: item[0])
        current = a
        for _t, point in cuts:
            if math.hypot(point[0] - current[0], point[1] - current[1]) > tolerance:
                result.append((current, point))
            current = point
        if math.hypot(b[0] - current[0], b[1] - current[1]) > tolerance:
            result.append((current, b))
    return result


def closed_loops_from_edges(edges, tolerance):
    """
    按容差串联线段，返回面积降序的闭合环（世界坐标）
    """
    try:
        import networkx as nx
    except Exception:
        return []
    if not edges:
        return []
    edges = split_self_intersections(edges, tolerance)
    points = [point for edge in edges for point in edge]
    cluster_of, centers = cluster_endpoint(points, tolerance)
    graph = nx.Graph()
    for index, (start, end) in enumerate(edges):
        node_a, node_b = cluster_of[index * 2], cluster_of[index * 2 + 1]
        if node_a != node_b:
            graph.add_edge(node_a, node_b)
    loops = []
    seen = set()
    for cycle in nx.cycle_basis(graph):
        if len(cycle) < 3:
            continue
        loop_points = [centers[node] for node in cycle]
        area = 0.0
        for (ax, ay), (bx, by) in zip(loop_points, loop_points[1:] + loop_points[:1]):
            area += ax * by - bx * ay
        area = abs(area) / 2
        if area <= 0:
            continue
        xs = [point[0] for point in loop_points]
        ys = [point[1] for point in loop_points]
        key = (round(area, 3), round(min(xs), 3), round(min(ys), 3), len(loop_points))
        if key in seen:
            continue
        seen.add(key)
        loops.append({
            "points": loop_points,
            "area": area,
            "bbox": (min(xs), min(ys), max(xs), max(ys)),
            "pointsCount": len(loop_points),
        })
    loops.sort(key=lambda item: item["area"], reverse=True)
    return loops


def open_end_stats(edges, tolerance):
    """
    返回 (开口端点数, 最大缺口)：缺口 = 每个开口端点到最近其它端点的最大距离
    """
    if not edges:
        return 0, 0.0
    points = [point for edge in edges for point in edge]
    cluster_of, _centers = cluster_endpoint(points, tolerance)
    counts = {}
    for node in cluster_of:
        counts[node] = counts.get(node, 0) + 1
    open_indices = [index for index, node in enumerate(cluster_of) if counts[node] == 1]
    if not open_indices:
        return 0, 0.0
    # 网格最近邻：避免大图开口端点两两比较的 O(n²)
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    span = max(max(xs) - min(xs), max(ys) - min(ys), tolerance, 1e-9)
    cell = max(tolerance * 10.0, span / 64.0)
    grid = {}
    for index, (x, y) in enumerate(points):
        grid.setdefault((int(math.floor(x / cell)), int(math.floor(y / cell))), []).append(index)
    max_gap = 0.0
    for index in open_indices:
        x, y = points[index]
        gx, gy = int(math.floor(x / cell)), int(math.floor(y / cell))
        best = None
        ring = 0
        while ring <= 64:
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if max(abs(dx), abs(dy)) != ring:
                        continue
                    for other in grid.get((gx + dx, gy + dy), ()):
                        if cluster_of[other] == cluster_of[index]:
                            continue
                        distance = math.hypot(x - points[other][0], y - points[other][1])
                        if best is None or distance < best:
                            best = distance
            if best is not None and ring * cell > best:
                break
            ring += 1
        if best is not None:
            max_gap = max(max_gap, best)
    return len(open_indices), max_gap


def circle_loop(circle, factor, samples=48):
    """
    圆本身就是闭合环：采样成多边形，供外轮廓闭合判定使用
    """
    radius_unit = float(circle.get("radiusUnit") or 0)
    if radius_unit <= 0:
        radius_unit = float(circle.get("radius") or 0) / max(factor, 1e-9)
    if radius_unit <= 0:
        return None
    cx = float(circle.get("xUnit") or 0)
    cy = float(circle.get("yUnit") or 0)
    points = [
        (cx + radius_unit * math.cos(2 * math.pi * index / samples),
         cy + radius_unit * math.sin(2 * math.pi * index / samples))
        for index in range(samples)
    ]
    return {
        "points": points,
        "area": math.pi * radius_unit * radius_unit,
        "bbox": (cx - radius_unit, cy - radius_unit, cx + radius_unit, cy + radius_unit),
        "pointsCount": samples,
        "source": "circle",
    }


def point_in_polygon(x, y, polygon):
    """
    射线法判断点是否在多边形内（mm 坐标）
    """
    inside = False
    for index, (x1, y1) in enumerate(polygon):
        x2, y2 = polygon[(index + 1) % len(polygon)]
        if (y1 > y) != (y2 > y):
            if x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                inside = not inside
    return inside


def circle_inside_profile(cx, cy, radius, polygon, samples=8):
    """
    圆整体落在轮廓内（含边界留 0.1% 余量），用于把圆判成孔
    """
    if radius <= 0 or not point_in_polygon(cx, cy, polygon):
        return False
    for index in range(samples):
        angle = 2 * math.pi * index / samples
        if not point_in_polygon(cx + radius * 0.999 * math.cos(angle), cy + radius * 0.999 * math.sin(angle), polygon):
            return False
    return True


def segment_length_inside(start, end, bounds):
    """
    线段落在矩形 bbox 内的长度（Liang-Barsky 裁剪）
    """
    bx0, by0, bx1, by1 = bounds
    ax, ay = start
    dx, dy = end[0] - ax, end[1] - ay
    t0, t1 = 0.0, 1.0
    for direction, distance in ((-dx, ax - bx0), (dx, bx1 - ax), (-dy, ay - by0), (dy, by1 - ay)):
        if abs(direction) < 1e-12:
            if distance < 0:
                return 0.0
            continue
        ratio = distance / direction
        if direction < 0:
            if ratio > t1:
                return 0.0
            t0 = max(t0, ratio)
        else:
            if ratio < t0:
                return 0.0
            t1 = min(t1, ratio)
    return math.hypot(dx, dy) * max(0.0, t1 - t0)


def union_loops_profile(loops, x0, y0, x1, y1, factor):
    """
    把多个闭合环合并成外轮廓，返回 mm 点列
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    width_mm = (x1 - x0) * factor
    height_mm = (y1 - y0) * factor
    if width_mm <= 0 or height_mm <= 0:
        return None
    scale = min(8.0, max(1.0, 1600.0 / max(width_mm, height_mm)))
    pad = 3  # 留边，避免贴边的外轮廓被画布裁切
    px_w = max(8, int(round(width_mm * scale))) + 2 * pad
    px_h = max(8, int(round(height_mm * scale))) + 2 * pad
    mask = np.zeros((px_h, px_w), dtype=np.uint8)
    for loop in loops:
        points = []
        for x, y in loop["points"]:
            px = int(round((x - x0) * factor * scale)) + pad
            py = int(round((y1 - y) * factor * scale)) + pad
            points.append([px, py])
        if len(points) >= 3:
            cv2.fillPoly(mask, [np.array(points, dtype=np.int32)], 255)
    contours, _hierarchy = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    perimeter = cv2.arcLength(contour, True)
    approx = cv2.approxPolyDP(contour, max(0.3, perimeter * 0.002), True)
    points = []
    for px, py in approx.reshape(-1, 2):
        points.append([round((px - pad) / scale, 3), round((px_h - pad - py) / scale, 3)])
    return points


def hatch_material_model(regions, profile_points):
    """
    HATCH 面域 -> 材料轮廓 / 材料内孔 / 轮廓内空腔（mm，视图坐标）。

    剖面视图里 hatch = 材料；外轮廓减材料 = 空腔。结果供 ``hatchMode=material``
    的材料轮廓建模与 ``multi_profile`` 的 pocket 候选使用
    """
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    if not regions or not profile_points or len(profile_points) < 3:
        return None
    xs = [float(point[0]) for point in profile_points]
    ys = [float(point[1]) for point in profile_points]
    width_mm = max(max(xs) - min(xs), 1e-6)
    height_mm = max(max(ys) - min(ys), 1e-6)
    scale = min(4.0, max(1.0, 1200.0 / max(width_mm, height_mm)))
    pad = 4
    px_w = max(8, int(round(width_mm * scale))) + 2 * pad
    px_h = max(8, int(round(height_mm * scale))) + 2 * pad
    origin_x, origin_y = min(xs), min(ys)

    def to_pixels(points):
        return np.array([
            [int(round((float(point[0]) - origin_x) * scale)) + pad,
             int(round((float(point[1]) - origin_y) * scale)) + pad]
            for point in points
        ], dtype=np.int32)

    def to_mm(contour, epsilon):
        approx = cv2.approxPolyDP(contour, max(0.3, epsilon), True)
        return [[round(px / scale + origin_x, 3), round(py / scale + origin_y, 3)]
                for px, py in approx.reshape(-1, 2)]

    material_mask = np.zeros((px_h, px_w), dtype=np.uint8)
    for region in regions:
        points = region.get("pointsMm") or []
        if len(points) >= 3:
            cv2.fillPoly(material_mask, [to_pixels(points)], 255)
    if cv2.countNonZero(material_mask) == 0:
        return None
    contours, hierarchy = cv2.findContours(material_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if not contours or hierarchy is None:
        return None
    externals = sorted(
        ((index, contour) for index, contour in enumerate(contours) if hierarchy[0][index][3] == -1),
        key=lambda item: cv2.contourArea(item[1]),
        reverse=True,
    )
    if not externals:
        return None
    material_area = cv2.contourArea(externals[0][1]) / (scale * scale)
    if material_area <= 0:
        return None
    material_profile = to_mm(externals[0][1], 0.3)
    material_regions = [
        {"pointsMm": to_mm(contour, 0.3), "areaMm2": round(cv2.contourArea(contour) / (scale * scale), 3)}
        for _index, contour in externals
        if cv2.contourArea(contour) / (scale * scale) >= 1.0
    ]
    material_holes = []
    outer_index = externals[0][0]
    for index, contour in enumerate(contours):
        if hierarchy[0][index][3] != outer_index:
            continue
        area = cv2.contourArea(contour) / (scale * scale)
        if area >= max(0.5, material_area * 0.002):
            material_holes.append({"pointsMm": to_mm(contour, 0.3), "areaMm2": round(area, 3)})

    profile_mask = np.zeros((px_h, px_w), dtype=np.uint8)
    profile_pixels = to_pixels(profile_points)
    cv2.fillPoly(profile_mask, [profile_pixels], 255)
    profile_area = cv2.contourArea(profile_pixels.reshape(-1, 1, 2)) / (scale * scale)
    void_mask = cv2.bitwise_and(profile_mask, cv2.bitwise_not(material_mask))
    void_contours, void_hierarchy = cv2.findContours(void_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    voids = []
    ring_voids = 0
    parents = set()
    if void_hierarchy is not None:
        parents = {item[3] for item in void_hierarchy[0] if item[3] != -1}
    for index, contour in enumerate(void_contours):
        if void_hierarchy is not None and void_hierarchy[0][index][3] != -1:
            continue
        if index in parents:
            # 环形空腔（材料是孤岛）无法用单多边形 pocket 表示，跳过并计数
            ring_voids += 1
            continue
        area = cv2.contourArea(contour) / (scale * scale)
        if area < max(1.0, profile_area * 0.005):
            continue
        voids.append({"pointsMm": to_mm(contour, 0.3), "areaMm2": round(area, 3)})
    voids.sort(key=lambda item: item["areaMm2"], reverse=True)
    return {
        "materialProfileMm": material_profile,
        "materialRegionsMm": material_regions[:8],
        "materialHolesMm": material_holes[:8],
        "voidRegionsMm": voids[:8],
        "ringVoidsSkipped": ring_voids,
        "materialAreaMm2": round(material_area, 3),
        "coveragePct": round(100.0 * material_area / profile_area, 2) if profile_area > 0 else None,
    }


def extract(path, output_dir, render_preview=True, clean=False, tolerance_mm=None):
    source = os.path.abspath(path)
    warnings = []
    workdir = tempfile.mkdtemp(prefix="fabbox-dxf-")
    dxf_path = source
    if source.lower().endswith(".dwg"):
        dxf_path, convert_warnings, _converted = convert_dwg(source, workdir)
        warnings.extend(convert_warnings)
    doc = load_dxf(dxf_path)
    cleanup = None
    if clean:
        from dxf_clean import DEFAULT_TOLERANCE_MM, clean_doc

        cleanup = clean_doc(doc, tolerance_mm or DEFAULT_TOLERANCE_MM, False)
        warnings.append("几何清理：实体 %d → %d，删除重复 %d / 退化 %d，吸附 %d 个端点（最大位移 %s mm）" % (
            cleanup["before"]["entities"], cleanup["after"]["entities"],
            cleanup["removed"]["duplicates"], cleanup["removed"]["degenerate"],
            cleanup["snapped"]["moved"], cleanup["snapped"]["maxMovedMm"]))
    msp = doc.modelspace()
    units = doc.header.get("$INSUNITS")
    unit_to_mm = UNIT_TO_MM.get(units, 1.0)
    if units is None:
        warnings.append("DXF 未声明单位，按 mm 处理；请核对比例")
    geometry = []
    texts = []
    dimensions = []
    native_circles = []
    hatches = []
    layer_counts = {}
    insert_count = 0
    block_text_failures = 0
    for entity in msp:
        kind = entity.dxftype()
        layer = getattr(entity.dxf, "layer", "")
        layer_counts[layer] = layer_counts.get(layer, 0) + 1
        if kind == "HATCH":
            region = hatch_region(entity)
            if region is not None:
                hatches.append(region)
            continue
        if kind == "INSERT":
            insert_count += 1
            # 块属性（明细表/标题栏常见）
            try:
                for attrib in getattr(entity, "attribs", []):
                    text = plain_text(attrib.dxf.text)
                    if text:
                        position = attrib.dxf.insert
                        texts.append({"text": text, "x": float(position[0]), "y": float(position[1]), "layer": getattr(attrib.dxf, "layer", layer), "source": "attrib"})
            except Exception:
                block_text_failures += 1
            # 块内文本/属性定义，转换到世界坐标
            try:
                for virtual in entity.virtual_entities():
                    if virtual.dxftype() not in ("TEXT", "MTEXT", "ATTDEF"):
                        continue
                    raw = virtual.plain_text() if virtual.dxftype() == "MTEXT" and hasattr(virtual, "plain_text") else virtual.dxf.text
                    text = plain_text(raw)
                    if not text:
                        continue
                    position = virtual.dxf.insert
                    texts.append({"text": text, "x": float(position[0]), "y": float(position[1]), "layer": getattr(virtual.dxf, "layer", layer), "source": "block"})
            except Exception:
                block_text_failures += 1
            continue
        if kind in ("TEXT", "MTEXT", "ATTRIB"):
            try:
                raw = entity.plain_text() if kind == "MTEXT" and hasattr(entity, "plain_text") else entity.dxf.text
                text = plain_text(raw)
                position = entity.dxf.insert
                if text:
                    texts.append({"text": text, "x": float(position[0]), "y": float(position[1]), "layer": layer})
            except Exception:
                continue
            continue
        excluded_layer = str(layer).upper() in ("FRAME", "TITLE", "NOTES", "DIM", "DIMENSION", "HATCH")
        if kind == "CIRCLE":
            try:
                center = entity.dxf.center
                native_circles.append({
                    "xUnit": float(center[0]), "yUnit": float(center[1]),
                    "radiusUnit": float(entity.dxf.radius),
                    "layer": layer, "source": "native-circle",
                })
            except Exception:
                pass
        if kind == "DIMENSION":
            try:
                measurement = float(entity.get_measurement())
                p2 = entity.dxf.defpoint2
                p3 = entity.dxf.defpoint3
                distance = math.hypot(p3[0] - p2[0], p3[1] - p2[1])
                dimensions.append({"value": measurement, "distance": distance, "x": float(entity.dxf.defpoint[0]), "y": float(entity.dxf.defpoint[1]), "layer": layer})
            except Exception:
                pass
            points = entity_points(entity)
        else:
            if excluded_layer:
                continue
            points = entity_points(entity)
        if points and not excluded_layer:
            box = entity_box(points)
            if box:
                closed = False
                if kind == "LWPOLYLINE":
                    closed = bool(entity.closed)
                elif kind == "POLYLINE":
                    closed = bool(entity.is_closed)
                geometry.append({
                    "kind": kind, "layer": layer, "box": box, "points": points, "closed": closed,
                })
    if insert_count:
        warnings.append("块引用 INSERT：" + str(insert_count) + " 个；块属性/块文字已尝试展开" + ("，失败 " + str(block_text_failures) + " 次" if block_text_failures else ""))
    if not geometry:
        raise RuntimeError("DXF 模型空间没有可识别几何实体")
    # 比例：每个图纸单位对应的真实毫米数
    ratios = []
    for dim in dimensions:
        if dim["distance"] > 0.5 and dim["value"] > 0:
            ratio = dim["value"] / dim["distance"]
            if 0.01 <= ratio <= 200:
                ratios.append(ratio)
    ratios.sort()
    scale_ratio = ratios[len(ratios) // 2] if ratios else 1.0
    factor = unit_to_mm * scale_ratio
    calibration = {
        "source": "dimensions" if ratios else "units",
        "dimensionSamples": len(ratios),
        "realPerUnit": round(factor, 6),
        "unitToMm": unit_to_mm,
        "scaleRatio": round(scale_ratio, 6),
    }
    if not ratios:
        warnings.append("没有可用的 DIMENSION 标定，比例按单位换算；建议人工核对")
    # 标题文本里的图纸比例（2:1 / 1:2），仅在尺寸标注无法标定时使用
    drawing_scale_text = ""
    drawing_scale = 1.0
    if not ratios:
        for text_item in texts:
            match = re.search(r"(?<!\d)(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)", text_item.get("text") or "")
            if match:
                try:
                    drawing_scale = float(match.group(2)) / float(match.group(1))
                except (ValueError, ZeroDivisionError):
                    drawing_scale = 1.0
                drawing_scale_text = match.group(1) + ":" + match.group(2)
                break
        if drawing_scale != 1.0:
            factor *= drawing_scale
            calibration["drawingScale"] = drawing_scale_text
            calibration["realPerUnit"] = round(factor, 6)
            warnings.append("比例来自标题栏：" + drawing_scale_text)
    # 实体扫描阶段还没有 factor，圆候选统一在这里换算到 mm
    for circle in native_circles:
        circle["x"] = circle["xUnit"] * factor
        circle["y"] = circle["yUnit"] * factor
        circle["radius"] = circle["radiusUnit"] * factor
        circle["diameter"] = circle["radius"] * 2
    loop_circles, loop_contours, loop_warning = loop_circle_candidates(geometry, factor)
    if loop_warning:
        warnings.append(loop_warning)
    if loop_circles:
        warnings.append("折线链圆拟合：" + str(len(loop_circles)) + " 个圆候选（含外圆/圆角，需复核）")
    # 轮廓闭合判定容差：与几何清理同口径（mm），换算回图纸单位
    try:
        from dxf_clean import DEFAULT_TOLERANCE_MM
        default_tolerance_mm = DEFAULT_TOLERANCE_MM
    except Exception:
        default_tolerance_mm = 0.01
    loop_tolerance = max(float(tolerance_mm or default_tolerance_mm), 1e-4) / max(factor, 1e-9)
    # 识别图框/标题栏表格，避免它们参与视图聚类。
    span_x = max(box[2] for box in (item["box"] for item in geometry)) - min(box[0] for box in (item["box"] for item in geometry))
    span_y = max(box[3] for box in (item["box"] for item in geometry)) - min(box[1] for box in (item["box"] for item in geometry))
    span = max(span_x, span_y, 1e-6)
    pad = max(span * 0.006, 0.5)
    horizontals = []
    verticals = []
    for item in geometry:
        if item["kind"] not in ("LINE", "LWPOLYLINE", "POLYLINE"):
            continue
        x0, y0, x1, y1 = item["box"]
        if (y1 - y0) < 1.0 and (x1 - x0) > span * 0.4:
            horizontals.append(item["box"])
        elif (x1 - x0) < 1.0 and (y1 - y0) > span * 0.3:
            verticals.append(item["box"])
    frame = None
    if horizontals and verticals:
        frame = [
            min(box[0] for box in horizontals + verticals),
            min(box[1] for box in horizontals + verticals),
            max(box[2] for box in horizontals + verticals),
            max(box[3] for box in horizontals + verticals),
        ]
    layered_frame = any(
        str(getattr(entity.dxf, "layer", "")).upper() in ("FRAME", "TITLE")
        for entity in msp
    )
    if layered_frame:
        # FABBOX 风格导出已把图框/标题拆到图层；
        # 几何启发式过滤会切掉真实视图边，优先信任图层。
        frame = None
    elif frame:
        # 只有图框右下角确实有标题栏文字才算图纸边框；否则轴对齐外形会被误当图框排除
        fw = frame[2] - frame[0]
        fh = frame[3] - frame[1]
        has_title_text = any(
            frame[0] + fw * 0.55 <= float(text["x"]) <= frame[2]
            and frame[1] <= float(text["y"]) <= frame[1] + fh * 0.22
            for text in texts
        )
        if not has_title_text:
            frame = None
    active = []
    for index, item in enumerate(geometry):
        x0, y0, x1, y1 = item["box"]
        if frame:
            fw = frame[2] - frame[0]
            fh = frame[3] - frame[1]
            on_frame = (
                abs(x0 - frame[0]) < pad or abs(x1 - frame[2]) < pad
                or abs(y0 - frame[1]) < pad or abs(y1 - frame[3]) < pad
            )
            in_title = x0 > frame[0] + fw * 0.55 and y0 < frame[1] + fh * 0.22
            if on_frame or in_title:
                continue
        active.append(index)
    if len(active) < 2:
        active = list(range(len(geometry)))
        warnings.append("图框/标题栏过滤后几何过少，回退全部实体")
    elif frame:
        warnings.append("已识别并排除图框/标题栏实体（不参与视图聚类）")
    boxes = [geometry[index]["box"] for index in active]
    parent = list(range(len(boxes)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    global_box = (
        min(box[0] for box in boxes), min(box[1] for box in boxes),
        max(box[2] for box in boxes), max(box[3] for box in boxes),
    )
    span = max(global_box[2] - global_box[0], global_box[3] - global_box[1], 1e-6)
    for i in range(len(boxes)):
        ax0, ay0, ax1, ay1 = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx0, by0, bx1, by1 = boxes[j]
            if ax0 - pad <= bx1 and bx0 <= ax1 + pad and ay0 - pad <= by1 and by0 <= ay1 + pad:
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[rb] = ra
    groups = {}
    for index in range(len(boxes)):
        groups.setdefault(find(index), []).append(index)
    views = []
    for indices in groups.values():
        x0 = min(boxes[index][0] for index in indices)
        y0 = min(boxes[index][1] for index in indices)
        x1 = max(boxes[index][2] for index in indices)
        y1 = max(boxes[index][3] for index in indices)
        width = x1 - x0
        height = y1 - y0
        if min(width, height) < span * 0.02 or len(indices) < 4:
            continue
        views.append({"box": (x0, y0, x1, y1), "indices": indices})
    diameter_labels = []
    for text_item in texts:
        raw = str(text_item.get("text") or "")
        for match in re.finditer(r"(?:Ø|Φ|φ|DIA|(?<![A-Z])D)\s*(\d+(?:\.\d+)?)", raw, re.IGNORECASE):
            try:
                diameter_labels.append(float(match.group(1)))
            except ValueError:
                pass
    views.sort(key=lambda item: (item["box"][0], -item["box"][1]))
    if not views:
        views = [{"box": global_box, "indices": list(range(len(boxes)))}]
        warnings.append("未能切分视图，回退整个模型空间")
    result_views = []
    for view_index, view in enumerate(views, start=1):
        x0, y0, x1, y1 = view["box"]
        local_texts = []
        for text in texts:
            cx = (text["x"] - x0) * factor
            cy = (y1 - text["y"]) * factor
            if 0 <= cx <= (x1 - x0) * factor + 8 and 0 <= cy <= (y1 - y0) * factor + 8:
                local_texts.append({"text": text["text"], "x": round(cx, 2), "y": round(cy, 2), "layer": text["layer"]})
        view_points = []
        for geometry_index in view["indices"]:
            view_points.extend((point[0], point[1]) for point in geometry[active[geometry_index]]["points"])
        # 轮廓硬依赖闭合环：先把视图内线段/圆弧串成闭环，串不出来才降级并报缺口
        view_geometry = [geometry[active[geometry_index]] for geometry_index in view["indices"]]
        view_edges = geometry_edges(view_geometry)
        view_closed = closed_loops_from_edges(view_edges, loop_tolerance)
        # 圆拟合环仍作为孔/型腔候选，但不作为轮廓主来源
        view_loops = [
            loop for loop in loop_contours
            if loop["bbox"][0] >= x0 - 1 and loop["bbox"][1] >= y0 - 1 and loop["bbox"][2] <= x1 + 1 and loop["bbox"][3] <= y1 + 1
        ]
        # 闭合多段线补首点，栅格描边时才能画成闭环
        edge_points = [
            item["points"] + ([item["points"][0]] if item.get("closed") and len(item["points"]) >= 3 else [])
            for item in view_geometry
        ]
        silhouette, raster_holes = raster_profile_holes(
            snap_point_lists(edge_points, loop_tolerance), x0, y0, x1, y1, factor)
        # 圆本身就是闭环：圆零件（法兰/圆板）没有线段可串，必须让圆参与外轮廓
        view_circle_loops = []
        for circle in list(loop_circles) + list(native_circles):
            x_unit = float(circle.get("xUnit", 0))
            y_unit = float(circle.get("yUnit", 0))
            if not (x0 - 1 <= x_unit <= x1 + 1 and y0 - 1 <= y_unit <= y1 + 1):
                continue
            loop = circle_loop(circle, factor)
            if loop is not None:
                view_circle_loops.append(loop)
        closed_candidates = sorted(view_closed + view_circle_loops, key=lambda item: item["area"], reverse=True)
        # 外轮廓必须由覆盖整个视图范围的闭环承担；否则内孔闭环会被误当成外形
        outer_tolerance = max(1.0 / max(factor, 1e-9), max(x1 - x0, y1 - y0) * 0.005)
        total_edge_length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in view_edges)
        view_area = max((x1 - x0) * (y1 - y0), 1e-9)
        outer_loop = None
        for candidate in closed_candidates:
            bx0, by0, bx1, by1 = candidate["bbox"]
            if (bx0 <= x0 + outer_tolerance and by0 <= y0 + outer_tolerance
                    and bx1 >= x1 - outer_tolerance and by1 >= y1 - outer_tolerance):
                outer_loop = candidate
                break
            # 中心线/标注线会伸出零件轮廓：按“环外边长占比”放宽，避免有效闭环被判死
            # 圆环的周长不在 view_edges 里，需要补进分子/分母；线环的边已在其中
            own_length = 0.0
            if candidate.get("source") == "circle":
                own_length = sum(
                    math.hypot(b[0] - a[0], b[1] - a[1])
                    for a, b in zip(candidate["points"], candidate["points"][1:] + candidate["points"][:1])
                )
            inside_length = own_length + sum(
                segment_length_inside(a, b, candidate["bbox"]) for a, b in view_edges
            )
            total_length = total_edge_length + own_length
            outside_ratio = (total_length - inside_length) / total_length if total_length > 0 else 1.0
            if candidate["area"] >= view_area * 0.10 and outside_ratio <= 0.35:
                outer_loop = candidate
                break
        if outer_loop is not None:
            view_loops = view_closed + view_loops
            profile_points = [
                [round((point[0] - x0) * factor, 3), round((y1 - point[1]) * factor, 3)]
                for point in outer_loop["points"]
            ]
            profile_source = "closed-loop"
            profile_closed = True
            open_ends, max_gap_mm, suggested_tolerance = 0, 0.0, None
        else:
            profile_closed = False
            open_ends, max_gap = open_end_stats(view_edges, loop_tolerance)
            max_gap_mm = round(max_gap * factor, 3)
            suggested_tolerance = round(max(max_gap * factor * 1.5, loop_tolerance * factor * 2), 3)
            if silhouette and len(silhouette) >= 3:
                profile_points = silhouette
                profile_source = "edge-silhouette-degraded"
            elif view_loops:
                union_profile = union_loops_profile(view_loops, x0, y0, x1, y1, factor)
                if union_profile and len(union_profile) >= 3:
                    profile_points = union_profile
                    profile_source = "loop-union-degraded"
                else:
                    fallback_loop = max(view_loops, key=lambda loop: loop["area"])
                    profile_points = [
                        [round((point[0] - x0) * factor, 3), round((y1 - point[1]) * factor, 3)]
                        for point in fallback_loop["points"]
                    ]
                    profile_source = "loop-degraded"
            else:
                hull = convex_hull(view_points)
                profile_points = [
                    [round((point[0] - x0) * factor, 3), round((y1 - point[1]) * factor, 3)]
                    for point in hull
                ]
                profile_source = "convex-hull-degraded"
            warnings.append("视图 %d 轮廓未闭合：开口端点 %d 个，最大缺口 %.3f mm（建议 toleranceMm ≥ %.3f）；轮廓降级为 %s，建议 clean=true 后重试" % (
                view_index, open_ends, max_gap_mm, suggested_tolerance, profile_source))
        local_circles = []
        for circle in list(loop_circles) + list(native_circles):
            x_unit = float(circle.get("xUnit", 0))
            y_unit = float(circle.get("yUnit", 0))
            if not (x0 - 1 <= x_unit <= x1 + 1 and y0 - 1 <= y_unit <= y1 + 1):
                continue
            local = dict(circle)
            local["x"] = round((x_unit - x0) * factor, 3)
            local["y"] = round((y1 - y_unit) * factor, 3)
            local["diameter"] = round(float(circle.get("radius", 0)) * 2, 3)
            local.setdefault("confidence", "high")
            local.setdefault("source", "loop-fit")
            local_circles.append(local)
        # 闭环外轮廓内的圆 = 孔：不再靠“直径占比”猜外圆
        if profile_closed:
            span_mm = min(
                max(point[0] for point in profile_points) - min(point[0] for point in profile_points),
                max(point[1] for point in profile_points) - min(point[1] for point in profile_points),
            )
            for circle in local_circles:
                diameter = float(circle.get("diameter") or 0)
                if diameter <= 0 or diameter >= span_mm * 0.98:
                    continue
                if circle_inside_profile(float(circle.get("x") or 0), float(circle.get("y") or 0), diameter / 2, profile_points):
                    circle["role"] = "hole"
        max_diameter = max((item.get("diameter", 0) for item in local_circles), default=0)
        view_span = min((x1 - x0) * factor, (y1 - y0) * factor, default=0) if False else min((x1 - x0) * factor, (y1 - y0) * factor)
        for circle in local_circles:
            diameter = float(circle.get("diameter") or 0)
            matched = next((value for value in diameter_labels if abs(value - diameter) <= max(0.25, diameter * 0.04)), None)
            circle["dimensionMatched"] = matched is not None
            if matched is not None:
                circle["matchedText"] = "Ø" + str(matched)
        # 同心圆组：最大的是外圆，最小的是孔；中间的是过渡/未知。
        groups = []
        for circle in local_circles:
            for group in groups:
                if abs(circle["x"] - group[0]["x"]) <= 0.5 and abs(circle["y"] - group[0]["y"]) <= 0.5:
                    group.append(circle)
                    break
            else:
                groups.append([circle])
        for group in groups:
            group.sort(key=lambda item: item.get("diameter", 0), reverse=True)
            for index, circle in enumerate(group):
                diameter = float(circle.get("diameter") or 0)
                if circle.get("role") == "hole":
                    continue  # 闭环包含性判定优先于直径启发式
                if not circle.get("role"):
                    circle["role"] = "unknown"
                if len(group) >= 2:
                    if index == 0 and diameter >= view_span * 0.5:
                        circle["role"] = "outer"
                    elif index == len(group) - 1 and diameter < group[0]["diameter"] * 0.9:
                        circle["role"] = "hole"
                    elif diameter < group[0]["diameter"] * 0.9:
                        circle["role"] = "unknown"
                else:
                    if max_diameter > 0 and diameter >= max_diameter * 0.85 and diameter >= view_span * 0.5:
                        circle["role"] = "outer"
                    elif circle.get("dimensionMatched"):
                        circle["role"] = "hole"
                    elif diameter < view_span * 0.35:
                        circle["role"] = "unknown"
                    else:
                        circle["role"] = "fillet"
        # 剖面线检测：剖视图主要由 45 度短斜线组成。
        short_total = 0
        short_diagonal = 0
        for geometry_index in view["indices"]:
            item = geometry[active[geometry_index]]
            item_points = item["points"]
            for a, b in zip(item_points, item_points[1:]):
                dx = (float(b[0]) - float(a[0])) * factor
                dy = (float(b[1]) - float(a[1])) * factor
                length = math.hypot(dx, dy)
                if length <= 1e-6 or length >= 5.0:
                    continue
                short_total += 1
                angle = math.degrees(math.atan2(dy, dx)) % 180.0
                if 20.0 < angle < 70.0 or 110.0 < angle < 160.0:
                    short_diagonal += 1
        hatch_score = (short_diagonal / short_total) if short_total > 0 else 0.0
        section_keywords = ("SECTION", "剖视", "剖面", "局部放大", "DETAIL")
        markers = [
            text_item.get("text") for text_item in texts
            if x0 - 25 <= float(text_item.get("x", 0)) <= x1 + 25
            and y0 - 25 <= float(text_item.get("y", 0)) <= y1 + 25
            and any(keyword in str(text_item.get("text") or "").upper() or keyword in str(text_item.get("text") or "") for keyword in section_keywords)
        ]
        # 闭环轮廓优先用精确内环，栅格孔只做兜底
        inner_pockets = internal_pockets(view_loops, profile_points, x0, y0, x1, y1, factor) if (profile_closed and view_loops) else []
        if not inner_pockets:
            inner_pockets = list(raster_holes or [])
            if not inner_pockets and view_loops:
                inner_pockets = internal_pockets(view_loops, profile_points, x0, y0, x1, y1, factor)
        local_dimensions = []
        for dim in dimensions:
            cx = (dim["x"] - x0) * factor
            cy = (y1 - dim["y"]) * factor
            if 0 <= cx <= (x1 - x0) * factor + 8 and 0 <= cy <= (y1 - y0) * factor + 8:
                local_dimensions.append({"value": dim["value"], "x": round(cx, 2), "y": round(cy, 2)})
        # HATCH 面域：剖面视图的实体填充 -> 厚度/材料区域线索
        local_hatches = []
        for region in hatches:
            bounds = entity_box(region["pointsUnit"])
            if bounds is None:
                continue
            hx0, hy0, hx1, hy1 = bounds
            if hx0 < x0 - 1 or hx1 > x1 + 1 or hy0 < y0 - 1 or hy1 > y1 + 1:
                continue
            perimeter_mm = region["perimeterUnit"] * factor
            area_mm2 = region["areaUnit2"] * factor * factor
            local_hatches.append({
                "pointsMm": [
                    [round((px - x0) * factor, 3), round((y1 - py) * factor, 3)]
                    for px, py in region["pointsUnit"]
                ],
                "areaMm2": round(area_mm2, 3),
                "perimeterMm": round(perimeter_mm, 3),
                "meanWidthMm": round(2.0 * area_mm2 / perimeter_mm, 3) if perimeter_mm > 0 else None,
                "pattern": region["pattern"],
                "solid": region["solid"],
                "layer": region["layer"],
            })
        local_hatches.sort(key=lambda item: item["areaMm2"], reverse=True)
        local_hatches = local_hatches[:8]
        hatch_area_mm2 = sum(item["areaMm2"] for item in local_hatches)
        view_area_mm2 = max((x1 - x0) * factor * (y1 - y0) * factor, 1e-9)
        hatch_ratio = hatch_area_mm2 / view_area_mm2
        is_section = bool(markers) or (hatch_score >= 0.18 and short_total > 50) or hatch_ratio >= 0.05
        hatch_model = hatch_material_model(local_hatches, profile_points) if local_hatches else None
        result_views.append({
            "index": view_index,
            "bboxPt": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "widthMm": round((x1 - x0) * factor, 2),
            "heightMm": round((y1 - y0) * factor, 2),
            "scale": "dxf",
            "segments": [],
            "circleCandidates": [],
            "texts": local_texts[:500],
            "dimensions": local_dimensions[:500],
            "profilePointsMm": profile_points,
            "profileSource": profile_source,
            "profileClosed": profile_closed,
            # 这三个字段只描述“轮廓是否闭合”：闭合时中心线等游离开口不计入
            "openEnds": open_ends,
            "maxGapMm": max_gap_mm,
            "suggestedToleranceMm": suggested_tolerance,
            "pockets": inner_pockets,
            "viewKind": "section" if is_section else "silhouette",
            "sectionMarkers": markers[:5],
            "hatchScore": round(hatch_score, 4),
            "hatchAreaMm2": round(hatch_area_mm2, 3),
            "hatchRegions": local_hatches,
            "hatchModel": hatch_model,
            "shortSegments": short_total,
            "circles": local_circles,
            "holes": [item for item in local_circles if item.get("role") == "hole" or (item.get("source") == "native-circle" and item.get("role") != "outer")],
            "holeCandidates": local_circles,
            "entityCount": len(view["indices"]),
            "png": None,
        })
    # 可选的整个模型空间栅格预览
    preview = None
    if render_preview:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            from ezdxf.addons.drawing import RenderContext, Frontend
            from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
            fig = plt.figure(figsize=(10, 10))
            ax = fig.add_axes([0, 0, 1, 1])
            ctx = RenderContext(doc)
            out = MatplotlibBackend(ax)
            Frontend(ctx, out).draw_layout(msp, finalize=True)
            preview = "dxf-preview.png"
            fig.savefig(os.path.join(output_dir, preview), dpi=140)
            plt.close(fig)
        except Exception as exc:
            warnings.append("DXF 预览渲染失败：" + str(exc)[:160])
            preview = None
    title_region = frame if frame else global_box
    title = extract_title(texts, title_region)
    if not title.get("number"):
        stem = os.path.splitext(os.path.basename(source))[0].upper()
        candidates = re.findall(r"[A-Z]{1,6}\d[\w.\-/]{3,}|\d{3,}[A-Z][\w.\-/]{2,}|\d{6,}", stem)
        candidates.sort(key=len, reverse=True)
        if candidates:
            title["number"] = candidates[0].strip()
            title["confidence"] = "filename"
            warnings.append("标题栏缺少图号，已由文件名推断：" + title["number"])
    if not title.get("name"):
        stem = os.path.splitext(os.path.basename(source))[0]
        if re.search(r"[\u4e00-\u9fff]", stem):
            title["name"] = stem
            warnings.append("标题栏缺少名称，已用文件名作为名称")
    bom = extract_bom(texts)
    if not title.get("number"):
        warnings.append("未能从 DXF 标题栏识别图号")
    if not bom:
        warnings.append("未能从 DXF 识别 BOM 表（可能是块/属性或 minimal DXF 丢失）")
    payload = {
        "file": os.path.basename(source),
        "title": title,
        "bom": bom,
        "sourceType": "dwg" if source.lower().endswith(".dwg") else "dxf",
        "units": units,
        "calibration": calibration,
        "viewCount": len(result_views),
        "views": result_views,
        "textCount": len(texts),
        "dimensionCount": len(dimensions),
        "layerCounts": sorted(({"layer": layer, "count": count} for layer, count in layer_counts.items()), key=lambda item: item["count"], reverse=True)[:20],
        "previewPng": preview,
        "circleCount": len(native_circles),
        "circleCandidates": loop_circles,
        "hatchCount": len(hatches),
        "cleanup": cleanup,
        "warnings": warnings,
    }
    stem = re.sub(r"[^\w\u4e00-\u9fa5.-]+", "_", os.path.splitext(os.path.basename(source))[0])
    with open(os.path.join(output_dir, stem + ".json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
    return payload


def extract_title(texts, region):
    """
    DXF/DWG 文本实体的标题栏启发式读取
    """
    x0, y0, x1, y1 = region
    width, height = x1 - x0, y1 - y0
    candidates = [t for t in texts if x0 + width * 0.45 <= t["x"] <= x1 and y0 - 2 <= t["y"] <= y0 + height * 0.55]
    if not candidates:
        candidates = [t for t in texts if t["x"] >= x0 + width * 0.5 and t["y"] <= y0 + height * 0.5]
    joined = " | ".join(t["text"] for t in candidates)
    scale = None
    scale_match = re.search(r"(?<!\d)(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)", joined)
    if scale_match:
        scale = scale_match.group(1) + ":" + scale_match.group(2)
    weight = None
    weight_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:g|克)\b", joined, re.IGNORECASE)
    if weight_match:
        try:
            weight = float(weight_match.group(1))
        except ValueError:
            weight = None
    material = ""
    material_match = re.search(r"(4045|3003|4343|6061|6063|G77|AL6061|SUS\d*|Q235|A3|丁腈橡胶)", joined, re.IGNORECASE)
    if material_match:
        material = material_match.group(1)
    thickness_match = re.search(r"\bT\s*(\d+(?:\.\d+)?)", joined, re.IGNORECASE)
    if thickness_match:
        material = (material + "," if material else "") + "T" + thickness_match.group(1)
    number = None
    number_candidates = []
    bad_tokens = ("C0.", "MM", "RA<", "R<", "°", "±", "倒角", "公差", "备注", "角度", "粗糙", "攻牙", "烧焊", "全周")
    for text in candidates:
        value = text["text"].strip()
        if re.fullmatch(r"[\d.\s:±+\-*/×xX]+", value):
            continue
        for match in re.finditer(r"[A-Z]{1,4}[-_ ]?\d[\w.\-/]{2,}|\d{6,}[\w\u4e00-\u9fff.\-/]*", value.upper()):
            code = match.group(0).strip()
            if any(token in code for token in bad_tokens):
                continue
            digits = len(re.findall(r"\d", code))
            groups = code.count("-")
            score = digits + 3 * groups
            if score < 4:
                continue
            number_candidates.append((score, abs(text["y"] - y0), -text["x"], code))
    if number_candidates:
        number_candidates.sort(reverse=True)
        number = number_candidates[0][3]
    name = ""
    bad_name_tokens = ("备注", "公差", "粗糙", "倒角", "毛刺", "攻牙", "烧焊", "未标注", "技术要求", "共模", "设变")
    def name_ok(value):
        text = value.strip()
        return (
            2 <= len(text) <= 18
            and re.search(r"[\u4e00-\u9fff]", text)
            and not text[0].isdigit()
            and not re.search(r"[°()\[\]/\\*]", text)
            and not any(token in text for token in bad_name_tokens)
            and text != number
        )
    if number:
        name_candidates = [t for t in candidates if name_ok(t["text"])]
        name_candidates.sort(key=lambda t: abs(t["x"] - (x1 - width * 0.2)) + abs(t["y"] - (y0 + height * 0.3)))
        if name_candidates:
            name = name_candidates[0]["text"]
    if not name:
        name_candidates = [t for t in candidates if name_ok(t["text"])]
        if name_candidates:
            name = name_candidates[0]["text"]
    return {
        "number": number,
        "numberCandidates": [item[3] for item in number_candidates[:5]],
        "confidence": "high" if number and number_candidates and number_candidates[0][0] >= 6 else ("medium" if number else "low"),
        "name": name,
        "material": material,
        "scale": scale,
        "weightG": weight,
        "region": [round(value, 2) for value in region],
        "texts": [t["text"] for t in candidates[:20]],
    }


def extract_bom(texts):
    """
    DXF 明细表启发式读取：定位 序号/名称/数量 表头，再按列读行
    """
    header = None
    for text in texts:
        value = text["text"]
        if "序号" in value and ("名称" in value or "代号" in value):
            header = text
            break
    if header is None:
        return []
    header_y = header["y"]
    header_height = 3.0
    columns = {}
    column_names = ["序号", "代号", "名称", "数量", "材料", "单件", "总计", "备注"]
    for text in texts:
        if abs(text["y"] - header_y) > header_height:
            continue
        for name in column_names:
            if name in text["text"] and name not in columns:
                columns[name] = text["x"]
    if "序号" not in columns or "名称" not in columns:
        return []
    rows_by_y = {}
    for text in texts:
        if text["y"] >= header_y - 0.5:
            continue
        if abs(text["x"] - header["x"]) > 260:
            continue
        key = round(text["y"] * 2) / 2
        rows_by_y.setdefault(key, []).append(text)
    parsed = []
    for y in sorted(rows_by_y, reverse=True):
        cells = sorted(rows_by_y[y], key=lambda item: item["x"])
        if not cells:
            continue
        row = {"seq": None, "code": "", "name": "", "qty": None, "material": "", "note": ""}
        for cell in cells:
            nearest = min(columns, key=lambda name: abs(columns[name] - cell["x"]))
            if nearest == "序号" and re.fullmatch(r"\d+", cell["text"]):
                row["seq"] = int(cell["text"])
            elif nearest == "代号":
                row["code"] += cell["text"]
            elif nearest == "名称":
                row["name"] = (row["name"] + " " + cell["text"]).strip()
            elif nearest == "数量" and re.fullmatch(r"\d+", cell["text"]):
                row["qty"] = int(cell["text"])
            elif nearest == "材料":
                row["material"] = (row["material"] + " " + cell["text"]).strip()
            elif nearest == "备注":
                row["note"] = (row["note"] + " " + cell["text"]).strip()
        if row["name"] and row["qty"] is not None:
            parsed.append(row)
    return parsed


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: drawing_dxf.py <json-config>")
    config = json.loads(sys.argv[1])
    path = config.get("path")
    output_dir = config.get("outputDir")
    if not path or not os.path.isfile(path):
        raise SystemExit("DWG/DXF 文件不存在：" + str(path))
    os.makedirs(output_dir, exist_ok=True)
    payload = extract(
        path,
        output_dir,
        render_preview=bool(config.get("preview", True)),
        clean=bool(config.get("clean", False)),
        tolerance_mm=config.get("toleranceMm"),
    )
    print(MARKER + json.dumps({
        "ok": True,
        "file": payload["file"],
        "views": payload["viewCount"],
        "calibration": payload["calibration"],
        "cleanup": payload.get("cleanup"),
        "warnings": payload["warnings"],
        "outputDir": output_dir,
    }, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=3)}, ensure_ascii=False))
        sys.exit(1)
