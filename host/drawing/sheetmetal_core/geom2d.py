"""
2D 几何工具：视图几何 -> 光栅区域 -> 闭合轮廓（外环 + 内环）。

设计要点（确定性、可复现）：
1. 输入是视图局部坐标（mm，y 向上）的线段/圆弧/圆；
2. 先做「开口桥接」：把断口（如百叶窗开口未画全的底边）用直线闭合，桥接距离与规则显式记录；
3. 再用光栅化 + 连通区域分析提取被线框围住的封闭区域（对内环来说就是孔/开口；
对截面视图来说就是材料截面），这比纯图论找环更鲁棒（自动处理 T 型连接、
线宽/线型、重复线）；
4. 区域轮廓用半线宽膨胀回中心线，误差 <= 半个像素。

所有函数只依赖 numpy / opencv
"""
from __future__ import annotations

import math

import cv2
import numpy as np

# 基础多边形


def polygon_area(points):
    """
    有符号面积（逆时针为正）
    """
    if len(points) < 3:
        return 0.0
    total = 0.0
    for (x0, y0), (x1, y1) in zip(points, list(points[1:]) + [points[0]]):
        total += x0 * y1 - x1 * y0
    return total / 2.0


def polygon_perimeter(points):
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, list(points[1:]) + [points[0]]))


def polygon_bbox(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def point_in_polygon(x, y, polygon):
    """
    射线法
    """
    inside = False
    n = len(polygon)
    for i in range(n):
        x0, y0 = polygon[i]
        x1, y1 = polygon[(i + 1) % n]
        if (y0 > y) != (y1 > y):
            xin = (x1 - x0) * (y - y0) / (y1 - y0 + 1e-30) + x0
            if xin > x:
                inside = not inside
    return inside


def simplify_closed(points, tolerance):
    """
    闭合多边形 RDP 简化（首尾保持）
    """
    pts = list(points)
    if len(pts) < 4 or tolerance <= 0:
        return pts
    if pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) < 4:
        return pts

    def rdp(seq):
        if len(seq) < 3:
            return seq
        (x0, y0), (x1, y1) = seq[0], seq[-1]
        dx, dy = x1 - x0, y1 - y0
        norm = math.hypot(dx, dy) or 1e-30
        best_i, best_d = 0, -1.0
        for i in range(1, len(seq) - 1):
            px, py = seq[i]
            d = abs(dy * (px - x0) - dx * (py - y0)) / norm
            if d > best_d:
                best_i, best_d = i, d
        if best_d > tolerance:
            left = rdp(seq[:best_i + 1])
            right = rdp(seq[best_i:])
            return left[:-1] + right
        return [seq[0], seq[-1]]

    # 以最远点对为切分，避免闭合多边形首尾相同导致 RDP 失效
    start = 0
    far = max(range(len(pts)), key=lambda i: (pts[i][0] - pts[start][0]) ** 2 + (pts[i][1] - pts[start][1]) ** 2)
    arc1 = rdp(pts[start:far + 1])
    arc2 = rdp(pts[far:] + [pts[start]])
    merged = arc1[:-1] + arc2[:-1]
    return merged if len(merged) >= 3 else pts


def snap_axis(points, tolerance=0.06):
    """
    把接近水平/垂直的边吸附成严格水平/垂直，并合并相邻重复点
    """
    pts = [[float(p[0]), float(p[1])] for p in points]
    result = [pts[0]]
    for p in pts[1:]:
        q = result[-1]
        if abs(p[0] - q[0]) <= tolerance:
            p = [q[0], p[1]]
        elif abs(p[1] - q[1]) <= tolerance:
            p = [p[0], q[1]]
        if math.hypot(p[0] - q[0], p[1] - q[1]) > 1e-9:
            result.append(p)
    if len(result) >= 3:
        q = result[-1]
        p = result[0]
        if abs(p[0] - q[0]) <= tolerance:
            result[0] = [q[0], p[1]]
        elif abs(p[1] - q[1]) <= tolerance:
            result[0] = [p[0], q[1]]
    return result


# 圆弧采样

def sample_arc(cx, cy, r, a0_deg, a1_deg, chord=0.05):
    """
    按弦高误差 chord(mm) 自适应采样圆弧，返回 [(x, y), ...]（含两端点）
    """
    sweep = (a1_deg - a0_deg) % 360.0
    if sweep < 1e-9:
        sweep = 360.0
    if r <= chord:
        step = math.radians(5.0)
    else:
        # 弦高 h = r*(1-cos(theta/2)) <= chord
        step = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - chord / r)))
    count = max(2, int(math.ceil(math.radians(sweep) / step)) + 1)
    return [(cx + r * math.cos(math.radians(a0_deg + sweep * i / (count - 1))),
             cy + r * math.sin(math.radians(a0_deg + sweep * i / (count - 1)))) for i in range(count)]


def sample_circle(cx, cy, r, chord=0.05):
    points = sample_arc(cx, cy, r, 0.0, 360.0, chord)
    points[-1] = points[0]
    return points


# 开口桥接


def polyline_endpoints(polylines):
    endpoints = []
    for polyline in polylines:
        if len(polyline) >= 2:
            endpoints.append((tuple(polyline[0]), tuple(polyline[-1])))
    return endpoints


def point_on_polyline_interior(x, y, polylines, skip_index, tol):
    for index, polyline in enumerate(polylines):
        if index == skip_index:
            continue
        for (x0, y0), (x1, y1) in zip(polyline, polyline[1:]):
            dx, dy = x1 - x0, y1 - y0
            length2 = dx * dx + dy * dy
            if length2 < 1e-18:
                continue
            t = ((x - x0) * dx + (y - y0) * dy) / length2
            if t < -1e-9 or t > 1 + 1e-9:
                continue
            px, py = x0 + t * dx, y0 + t * dy
            if math.hypot(x - px, y - py) <= tol:
                return True
    return False


def bridge_gaps(polylines, join_tol=0.25, bridge_tol=3.5, max_bridges=24):
    """
    把断开的折线端点接起来。

    - join_tol：端点与其他线内部/端点重合判定（T 型连接不视为开口）；
    - bridge_tol：真实断口（例如百叶窗开口被画开的部分）的最大桥接长度；
    - 返回 (polylines, bridges)，bridges 记录桥接线段，供 assumptions 使用。
    贪心：每次取全局最短的候选对，避免长桥接先占位
    """
    polylines = [list(polyline) for polyline in polylines]
    bridges = []
    used = set()
    while len(bridges) < max_bridges:
        # 收集开放端点（出现一次、且不落在其他线内部）
        endpoint_count = {}
        for index, polyline in enumerate(polylines):
            for end in (0, -1):
                key = (round(polyline[end][0], 4), round(polyline[end][1], 4))
                endpoint_count.setdefault(key, []).append((index, end))
        candidates = []
        for key, occurrences in endpoint_count.items():
            if len(occurrences) != 1:
                continue
            index, end = occurrences[0]
            if (index, end) in used:
                continue
            x, y = key
            if point_on_polyline_interior(x, y, polylines, index, join_tol):
                continue
            for other_key, other_occurrences in endpoint_count.items():
                if other_key == key or len(other_occurrences) != 1:
                    continue
                oi, oend = other_occurrences[0]
                if (oi, oend) in used:
                    continue
                # 不桥接同一条线的两个端点（除自闭合小环外）
                distance = math.hypot(other_key[0] - x, other_key[1] - y)
                if distance <= bridge_tol:
                    candidates.append((distance, (index, end), (oi, oend), (x, y), other_key))
        if not candidates:
            break
        candidates.sort(key=lambda item: item[0])
        distance, a, b, pa, pb = candidates[0]
        used.add(a)
        used.add(b)
        bridges.append({'a': [pa[0], pa[1]], 'b': [pb[0], pb[1]], 'lengthMm': round(distance, 4)})
        # 把桥接作为新折线加入（两端点已 used，不会重复桥接）
        polylines.append([list(pa), list(pb)])
    return polylines, bridges


# 光栅区域提取

def rasterize(polylines, circles, bounds, px_per_mm, line_mm=0.08):
    x0, y0, x1, y1 = bounds
    margin = 2.0
    width = max(8, int(math.ceil((x1 - x0 + 2 * margin) * px_per_mm)))
    height = max(8, int(math.ceil((y1 - y0 + 2 * margin) * px_per_mm)))
    mask = np.zeros((height, width), dtype=np.uint8)

    def convert(points):
        return np.array([[int(round((x - x0 + margin) * px_per_mm)),
                          int(round((y - y0 + margin) * px_per_mm))] for x, y in points], dtype=np.int32)

    line_px = max(1, int(round(line_mm * px_per_mm)))
    for polyline in polylines:
        if len(polyline) < 2:
            continue
        pts = convert(polyline)
        cv2.polylines(mask, [pts.reshape(-1, 1, 2)], False, 255, line_px, cv2.LINE_8)
    for circle in circles:
        cx, cy, radius = circle['cx'], circle['cy'], circle['r']
        pts = convert([(cx + radius * math.cos(2 * math.pi * i / 96),
                        cy + radius * math.sin(2 * math.pi * i / 96)) for i in range(97)])
        cv2.polylines(mask, [pts.reshape(-1, 1, 2)], True, 255, line_px, cv2.LINE_8)
    return mask, (x0 - margin, y0 - margin), px_per_mm


def regions_from_mask(mask, origin, px_per_mm, min_area_mm2):
    """
    返回被线框完全围住的封闭区域（不含外部背景）
    """
    free = (mask == 0).astype(np.uint8) * 255
    count, labels = cv2.connectedComponents(free, connectivity=4)
    background_label = labels[0, 0]
    regions = []
    for label in range(1, count):
        if label == background_label:
            continue
        region_mask = (labels == label).astype(np.uint8) * 255
        area_px = int(np.count_nonzero(region_mask))
        area_mm2 = area_px / (px_per_mm * px_per_mm)
        if area_mm2 < min_area_mm2:
            continue
        contours, _ = cv2.findContours(region_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not contours:
            continue
        contour = max(contours, key=cv2.contourArea)
        points = [(float(p[0][0]) / px_per_mm + origin[0], float(p[0][1]) / px_per_mm + origin[1]) for p in contour]
        if len(points) < 3:
            continue
        regions.append({'areaMm2': area_mm2, 'points': points})
    regions.sort(key=lambda item: item['areaMm2'], reverse=True)
    return regions


def extract_regions(polylines, circles, bounds, min_area_mm2=20.0, max_pixels=4096,
                    bridge_tol=3.5, join_tol=0.25):
    """
    视图 -> 封闭区域列表（按面积降序）。

    bounds: 视图局部坐标 bbox [x0,y0,x1,y1]。
    返回 {'regions': [...], 'bridges': [...], 'pxPerMm': float, 'polylines': [...]}
    """
    x0, y0, x1, y1 = bounds
    span = max(x1 - x0, y1 - y0, 1e-6)
    px_per_mm = max(2.0, min(80.0, max_pixels / span))
    polylines = [list(item) for item in polylines if len(item) >= 2]
    polylines, bridges = bridge_gaps(polylines, join_tol=join_tol, bridge_tol=bridge_tol)
    mask, origin, px_per_mm = rasterize(polylines, circles, [x0, y0, x1, y1], px_per_mm)
    # 区域 mask 需要把轮廓线按半线宽膨胀回中心线，这里直接对 free mask 做闭运算的逆操作：
    # 先腐蚀 free 区域再膨胀，可削掉线宽造成的内缩（宽度约 line_px）
    line_px = max(1, int(round(0.08 * px_per_mm)))
    regions = regions_from_mask(mask, origin, px_per_mm, min_area_mm2)
    # 半线宽回补：区域内缩约 line_px/2 像素
    for region in regions:
        offset = (line_px / 2.0) / px_per_mm
        region['points'] = offset_closed(region['points'], offset)
        region['points'] = simplify_closed(region['points'], max(0.03, 0.6 / px_per_mm))
    return {'regions': regions, 'bridges': bridges, 'pxPerMm': px_per_mm,
            'polylines': polylines}


def offset_closed(points, distance):
    """
    把闭合多边形沿法向外扩 distance（简单顶点偏移，适用于小距离）
    """
    if len(points) < 3 or abs(distance) < 1e-12:
        return [list(p) for p in points]
    signed = polygon_area(points)
    if signed < 0:
        points = list(reversed(points))
    result = []
    n = len(points)
    for i in range(n):
        prev_p = points[(i - 1) % n]
        cur = points[i]
        next_p = points[(i + 1) % n]
        d0 = (cur[0] - prev_p[0], cur[1] - prev_p[1])
        d1 = (next_p[0] - cur[0], next_p[1] - cur[1])
        n0 = unit_normal(d0)
        n1 = unit_normal(d1)
        nx, ny = n0[0] + n1[0], n0[1] + n1[1]
        norm = math.hypot(nx, ny)
        if norm < 1e-9:
            nx, ny, norm = n0[0], n0[1], 1.0
        result.append([cur[0] + distance * nx / norm, cur[1] + distance * ny / norm])
    return result


def unit_normal(direction):
    dx, dy = direction
    length = math.hypot(dx, dy) or 1e-30
    # 逆时针多边形的外法向 = (dy, -dx)/len
    return (dy / length, -dx / length)


# 圆/区域匹配


def match_circle(region, circles, tolerance_ratio=0.2):
    """
    若区域轮廓与某个圆匹配（面积、box），返回该圆
    """
    points = region['points']
    area = polygon_area(points)
    box = polygon_bbox(points)
    width, height = box[2] - box[0], box[3] - box[1]
    if not circles:
        return None
    best = None
    best_error = 1e9
    for circle in circles:
        expected_area = math.pi * circle['r'] ** 2
        if expected_area <= 0:
            continue
        area_error = abs(area - expected_area) / expected_area
        size_error = max(abs(width - 2 * circle['r']), abs(height - 2 * circle['r'])) / max(2 * circle['r'], 1e-6)
        if area_error <= tolerance_ratio and size_error <= tolerance_ratio:
            error = area_error + size_error
            if error < best_error:
                best = circle
                best_error = error
    return best


# 矢量平面图 / 面提取

def seg_point_distance(px, py, x0, y0, x1, y1):
    dx, dy = x1 - x0, y1 - y0
    length2 = dx * dx + dy * dy
    if length2 < 1e-18:
        return math.hypot(px - x0, py - y0), 0.0
    t = ((px - x0) * dx + (py - y0) * dy) / length2
    tc = max(0.0, min(1.0, t))
    return math.hypot(px - (x0 + tc * dx), py - (y0 + tc * dy)), t


def segment_intersection(a, b):
    """
    两线段严格相交（不含端点重合）返回交点，否则 None
    """
    (ax0, ay0), (ax1, ay1) = a
    (bx0, by0), (bx1, by1) = b
    dxa, dya = ax1 - ax0, ay1 - ay0
    dxb, dyb = bx1 - bx0, by1 - by0
    denom = dxa * dyb - dya * dxb
    if abs(denom) < 1e-12:
        return None
    t = ((bx0 - ax0) * dyb - (by0 - ay0) * dxb) / denom
    u = ((bx0 - ax0) * dya - (by0 - ay0) * dxa) / denom
    if 1e-6 < t < 1 - 1e-6 and 1e-6 < u < 1 - 1e-6:
        return (ax0 + t * dxa, ay0 + t * dya)
    return None


def split_segments(polylines, tol=0.02):
    """
    把折线拆成线段，并在 T 型连接 / 交叉处打断
    """
    segments = []
    for polyline in polylines:
        for (x0, y0), (x1, y1) in zip(polyline, polyline[1:]):
            if math.hypot(x1 - x0, y1 - y0) > 1e-9:
                segments.append([(float(x0), float(y0)), (float(x1), float(y1))])
    endpoints = []
    for segment in segments:
        endpoints.extend(segment)
    split_points = [[] for _ in segments]
    for index, segment in enumerate(segments):
        (x0, y0), (x1, y1) = segment
        length = math.hypot(x1 - x0, y1 - y0)
        for px, py in endpoints:
            distance, t = seg_point_distance(px, py, x0, y0, x1, y1)
            if distance <= tol and 1e-6 < t < 1 - 1e-6:
                split_points[index].append(t)
    for i in range(len(segments)):
        for j in range(i + 1, len(segments)):
            point = segment_intersection(segments[i], segments[j])
            if point is None:
                continue
            for index in (i, j):
                (x0, y0), (x1, y1) = segments[index]
                length = math.hypot(x1 - x0, y1 - y0)
                t = ((point[0] - x0) * (x1 - x0) + (point[1] - y0) * (y1 - y0)) / (length * length)
                split_points[index].append(t)
    result = []
    for index, segment in enumerate(segments):
        (x0, y0), (x1, y1) = segment
        params = sorted(set(round(t, 9) for t in split_points[index]))
        previous = 0.0
        for t in params + [1.0]:
            if t - previous < 1e-9:
                continue
            result.append([(x0 + (x1 - x0) * previous, y0 + (y1 - y0) * previous),
                           (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)])
            previous = t
    return result


def vertex_key(point, tol):
    return (round(point[0] / tol), round(point[1] / tol))


def extract_faces(polylines, join_tol=0.25, bridge_tol=3.5, simplify=0.02):
    """
    平面直线图 -> 面（多边形）列表。

    返回 {'faces': [{'points', 'areaSigned'}], 'outer': 外轮廓, 'holes': [...], 'bridges': [...]}
    - 先做开口桥接（断口闭合），再拆段/求交/打断，构图；
    - 反复剪掉度为 1 的悬边；
    - 有向半边按「从反向出发的最小时针转角」追踪每个面；
    - 外轮廓 = |面积| 最大的面（外边界与内边界可能同尺寸，按 |面积| 去重）
    """
    polylines = [list(item) for item in polylines if len(item) >= 2]
    polylines, bridges = bridge_gaps(polylines, join_tol=join_tol, bridge_tol=bridge_tol)
    segments = split_segments(polylines, tol=join_tol)
    tol = max(join_tol, 1e-4)
    vertex_of = {}
    positions = []
    edges = []
    for segment in segments:
        indices = []
        for point in segment:
            key = vertex_key(point, tol)
            if key not in vertex_of:
                vertex_of[key] = len(positions)
                positions.append(point)
            indices.append(vertex_of[key])
        if indices[0] != indices[1]:
            edges.append((indices[0], indices[1]))
    adjacency = {}
    for a, b in edges:
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    # 剪掉悬边（度 1）
    changed = True
    while changed:
        changed = False
        for vertex in list(adjacency.keys()):
            neighbours = adjacency.get(vertex)
            if not neighbours:
                adjacency.pop(vertex, None)
                continue
            if len(neighbours) == 1:
                other = next(iter(neighbours))
                adjacency[vertex].discard(other)
                adjacency[other].discard(vertex)
                if not adjacency[vertex]:
                    adjacency.pop(vertex, None)
                changed = True
    angle_cache = {}
    for vertex, neighbours in adjacency.items():
        vx, vy = positions[vertex]
        items = []
        for other in neighbours:
            ox, oy = positions[other]
            items.append((math.atan2(oy - vy, ox - vx) % (2 * math.pi), other))
        items.sort()
        angle_cache[vertex] = items
    visited = set()

    def next_vertex(current, previous):
        back = (math.atan2(positions[previous][1] - positions[current][1],
                           positions[previous][0] - positions[current][0])) % (2 * math.pi)
        best, best_delta = None, None
        for angle, other in angle_cache.get(current, []):
            if other == previous and len(angle_cache.get(current, [])) > 1:
                continue
            delta = (back - angle) % (2 * math.pi)
            if delta < 1e-9:
                delta = 2 * math.pi
            if best_delta is None or delta < best_delta:
                best, best_delta = other, delta
        return best

    faces = []
    for vertex, neighbours in adjacency.items():
        for other in neighbours:
            if (vertex, other) in visited:
                continue
            polygon = [vertex]
            current, previous = other, vertex
            guard = 0
            while True:
                visited.add((previous, current))
                polygon.append(current)
                following = next_vertex(current, previous)
                if following is None:
                    polygon = []
                    break
                previous, current = current, following
                guard += 1
                if current == vertex and previous != vertex:
                    break
                if guard > 200000:
                    polygon = []
                    break
            if len(polygon) < 4:
                continue
            points = [positions[index] for index in polygon[:-1]] if polygon[-1] == polygon[0] else \
                     [positions[index] for index in polygon]
            if points[0] == points[-1]:
                points = points[:-1]
            if len(points) < 3:
                continue
            simplified = simplify_closed(points, simplify)
            area = polygon_area(simplified)
            if abs(area) < 1e-6:
                continue
            faces.append({'points': simplified, 'areaSigned': area})
    # 去重（同一多边形可能由不同起点/方向重复追踪）
    unique = []
    for face in sorted(faces, key=lambda item: -abs(item['areaSigned'])):
        duplicated = False
        for kept in unique:
            if abs(abs(face['areaSigned']) - abs(kept['areaSigned'])) <= max(0.02, 1e-4 * abs(kept['areaSigned'])):
                box_a = polygon_bbox(face['points'])
                box_b = polygon_bbox(kept['points'])
                if max(abs(a - b) for a, b in zip(box_a, box_b)) <= 0.1:
                    duplicated = True
                    break
        if not duplicated:
            unique.append(face)
    if not unique:
        return {'faces': [], 'outer': [], 'holes': [], 'bridges': bridges}
    # 外轮廓优先取「无界面」（有符号面积为负、|面积|最大）：
    # 截面视图里材料面可能比外形面更大（例如开口/百叶窗轮廓被算进材料面），
    # 取无界面才能得到真正的零件外形轮廓。
    negative = [face for face in unique if face['areaSigned'] < 0]
    if negative:
        outer = max(negative, key=lambda item: abs(item['areaSigned']))['points']
    else:
        outer = max(unique, key=lambda item: abs(item['areaSigned']))['points']
    outer_box = polygon_bbox(outer)
    holes = []
    margin = 0.5
    for face in unique:
        if face['points'] is outer:
            continue
        outer_area = abs(polygon_area(outer))
        if face['points'] is outer:
            continue
        if abs(face['areaSigned']) >= 0.999 * outer_area:
            continue
        box = polygon_bbox(face['points'])
        if box[0] <= outer_box[0] + margin or box[1] <= outer_box[1] + margin or \
                box[2] >= outer_box[2] - margin or box[3] >= outer_box[3] - margin:
            continue
        holes.append({'points': face['points'], 'areaMm2': abs(face['areaSigned']),
                      'signedArea': face['areaSigned']})
    return {'faces': unique, 'outer': outer, 'holes': holes, 'bridges': bridges}
