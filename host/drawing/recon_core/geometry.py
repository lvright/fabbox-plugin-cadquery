"""
视图几何后处理：共线合并、圆弧/圆拟合、闭合环追踪、剖面线评分。

输入均为 PDF pt（页面坐标，y 向下）；输出仍为 pt，由 IR 组装层统一换算成视图局部 mm
"""
import math
from collections import defaultdict

from pdfgeom import fit_circle

SNAP_PT = 0.30
SHORT_SEGMENT_PT = 4.0
ARC_RMS_RATIO = 0.02
MIN_ARC_R_PT = 1.5


class VertexSnapper:
    """
    带容差的端点吸附（网格 + 邻域搜索，避免取整边界导致同一点被拆成两个）
    """

    def __init__(self, tolerance):
        self.tolerance = tolerance
        self.cell = max(1e-6, tolerance * 2.0)
        self.points = []
        self.grid = defaultdict(list)

    def snap(self, x, y, tolerance=None):
        tolerance = self.tolerance if tolerance is None else tolerance
        cell = self.cell
        cx = int(math.floor(x / cell))
        cy = int(math.floor(y / cell))
        best = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for index in self.grid.get((cx + dx, cy + dy), ()):
                    px, py = self.points[index]
                    distance = math.hypot(px - x, py - y)
                    if distance <= tolerance and (best is None or distance < best[0]):
                        best = (distance, index)
        if best is not None:
            return best[1]
        index = len(self.points)
        self.points.append((x, y))
        self.grid.setdefault((cx, cy), []).append(index)
        return index

    def point(self, index):
        return self.points[index]


def line_params(segment):
    x1, y1, x2, y2 = segment["x1"], segment["y1"], segment["x2"], segment["y2"]
    dx, dy = x2 - x1, y2 - y1
    length = math.hypot(dx, dy)
    theta = math.atan2(dy, dx) % math.pi
    nx, ny = -math.sin(theta), math.cos(theta)
    rho = nx * x1 + ny * y1
    if rho < 0:
        rho = -rho
    elif abs(rho) < 1e-9:
        rho = 0.0
    return theta, rho, length, (dx / length if length else 0.0, dy / length if length else 0.0)


def merge_collinear(segments, tol_angle=0.0105, tol_rho=0.35, tol_gap=0.6):
    """
    按 (角度, 法向距离) 聚类合并共线线段；返回 [{x1,y1,x2,y2,w,merged}]
    """
    buckets = defaultdict(list)
    params = []
    for index, segment in enumerate(segments):
        theta, rho, length, direction = line_params(segment)
        params.append((theta, rho, length, direction))
        key = (int(round(theta / 0.0174533)), int(round(rho)))
        buckets[key].append(index)
    parent = list(range(len(segments)))

    def find(value):
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for key, indices in buckets.items():
        keys = [(key[0] + dx, key[1] + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
        for other_key in keys:
            other = buckets.get(other_key)
            if not other:
                continue
            for first in indices:
                theta1, rho1, _length1, direction1 = params[first]
                x1, y1 = segments[first]["x1"], segments[first]["y1"]
                for second in other:
                    if first == second or segments[first]["w"] != segments[second]["w"]:
                        continue
                    theta2, rho2, _length2, _direction2 = params[second]
                    if abs(theta1 - theta2) > tol_angle or abs(rho1 - rho2) > tol_rho:
                        continue
                    x2, y2 = segments[second]["x1"], segments[second]["y1"]
                    along = (x2 - x1) * direction1[0] + (y2 - y1) * direction1[1]
                    other_along = along + (segments[second]["x2"] - segments[second]["x1"]) * direction1[0] \
                        + (segments[second]["y2"] - segments[second]["y1"]) * direction1[1]
                    low1, high1 = 0.0, params[first][2]
                    low2, high2 = min(along, other_along), max(along, other_along)
                    gap = max(low1, low2) - min(high1, high2)
                    if gap > tol_gap:
                        continue
                    union(first, second)
    groups = defaultdict(list)
    for index in range(len(segments)):
        groups[find(index)].append(index)
    result = []
    for members in groups.values():
        direction = params[members[0]][3]
        projections = []
        for index in members:
            segment = segments[index]
            center = ((segment["x1"] + segment["x2"]) / 2.0, (segment["y1"] + segment["y2"]) / 2.0)
            projections.append(center[0] * direction[0] + center[1] * direction[1])
        # 用两端点投影精确计算延展
        endpoints = []
        for index in members:
            segment = segments[index]
            for x, y in ((segment["x1"], segment["y1"]), (segment["x2"], segment["y2"])):
                endpoints.append((x * direction[0] + y * direction[1], x, y))
        endpoints.sort()
        t0, x0, y0 = endpoints[0]
        t1, x2, y2 = endpoints[-1]
        if t1 - t0 < 0.05:
            continue
        result.append({"x1": x0, "y1": y0, "x2": x2, "y2": y2,
                       "w": segments[members[0]]["w"], "merged": len(members),
                       "segIndex": members[0], "members": list(members)})
    return result


def snap_key(x, y, tolerance=SNAP_PT):
    return (int(round(x / tolerance)), int(round(y / tolerance)))


def chain_short_segments(segments, short_indices):
    """
    把短线段（全局索引）按端点吸附串成有向折线链，用于圆弧/直线拟合
    """
    short = sorted(short_indices)
    if not short:
        return []
    snapper = VertexSnapper(SNAP_PT * 1.6)

    def vertex(x, y):
        return snapper.snap(x, y)

    edges = []
    for index in short:
        segment = segments[index]
        v0 = vertex(segment["x1"], segment["y1"])
        v1 = vertex(segment["x2"], segment["y2"])
        if v0 == v1:
            continue
        edges.append({"v0": v0, "v1": v1, "segIndex": index, "w": segment["w"]})
    if not edges:
        return []
    adjacency = defaultdict(list)
    for edge_index, edge in enumerate(edges):
        adjacency[edge["v0"]].append(edge_index)
        adjacency[edge["v1"]].append(edge_index)
    used = [False] * len(edges)
    chains = []
    for seed in range(len(edges)):
        if used[seed]:
            continue
        used[seed] = True
        sequence = [(seed, edges[seed]["v0"], edges[seed]["v1"])]
        # 向前延伸
        guard = 0
        while guard < 6000:
            guard += 1
            current = sequence[-1][2]
            next_edge = None
            for candidate in adjacency[current]:
                if used[candidate]:
                    continue
                edge = edges[candidate]
                other = edge["v1"] if edge["v0"] == current else edge["v0"]
                if other != current:
                    next_edge = (candidate, current, other)
                    break
            if next_edge is None:
                break
            used[next_edge[0]] = True
            sequence.append(next_edge)
        # 向后延伸
        guard = 0
        while guard < 6000:
            guard += 1
            current = sequence[0][1]
            previous_edge = None
            for candidate in adjacency[current]:
                if used[candidate]:
                    continue
                edge = edges[candidate]
                other = edge["v1"] if edge["v0"] == current else edge["v0"]
                if other != current:
                    previous_edge = (candidate, other, current)
                    break
            if previous_edge is None:
                break
            used[previous_edge[0]] = True
            sequence.insert(0, previous_edge)
        points = [snapper.point(sequence[0][1])]
        for _edge, _from, to_vertex in sequence:
            points.append(snapper.point(to_vertex))
        closed = len(points) > 2 and math.hypot(points[0][0] - points[-1][0],
                                                points[0][1] - points[-1][1]) < SNAP_PT * 2
        chains.append({"points": points, "segments": [item[0] for item in sequence],
                       "closed": closed,
                       "width": segments[edges[sequence[0][0]]["segIndex"]]["w"],
                       "globalIndices": [edges[item[0]]["segIndex"] for item in sequence]})
    return chains


def simplify_points(points, tolerance=0.35):
    """
    Ramer-Douglas-Peucker
    """
    if len(points) < 3:
        return points
    stack = [(0, len(points) - 1)]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    while stack:
        start, end = stack.pop()
        if end - start < 2:
            continue
        x1, y1 = points[start]
        x2, y2 = points[end]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length <= 1e-9:
            continue
        best = (0.0, -1)
        for index in range(start + 1, end):
            px, py = points[index]
            distance = abs(dx * (py - y1) - dy * (px - x1)) / length
            if distance > best[0]:
                best = (distance, index)
        if best[1] >= 0 and best[0] > tolerance:
            keep[best[1]] = True
            stack.append((start, best[1]))
            stack.append((best[1], end))
    return [point for index, point in enumerate(points) if keep[index]]


def fit_arcs_from_chains(chains):
    arcs = []
    for chain_index, chain in enumerate(chains):
        points = chain["points"]
        if len(points) < 4:
            continue
        if chain["closed"] and len(points) >= 8:
            points_for_fit = points[:-1]
        else:
            points_for_fit = points
        fit = fit_circle(points_for_fit)
        if not fit:
            continue
        radius = fit["r"]
        if radius < MIN_ARC_R_PT:
            continue
        rms_limit = max(0.06, radius * ARC_RMS_RATIO)
        if fit["rms"] > rms_limit:
            continue
        if fit["sweep"] < math.radians(12):
            continue
        start_angle = math.atan2(points[0][1] - fit["cy"], points[0][0] - fit["cx"])
        end_angle = math.atan2(points[-1][1] - fit["cy"], points[-1][0] - fit["cx"])
        closed = chain["closed"]
        if closed:
            start_angle = 0.0
            end_angle = math.degrees(fit["sweep"]) % 360.0
            end_angle = math.degrees(fit["sweep"])
        else:
            start_angle = math.degrees(start_angle)
            end_angle = start_angle + math.degrees(fit["sweep"]) * (1 if not is_clockwise(points, fit) else -1)
        arcs.append({
            "cx": fit["cx"], "cy": fit["cy"], "r": radius,
            "a0": round(start_angle, 2), "a1": round(end_angle, 2),
            "closed": bool(closed), "sweepDeg": round(math.degrees(fit["sweep"]), 2),
            "rms": round(fit["rms"], 4), "width": chain["width"],
            "points": points, "chainIndex": chain_index,
            "source": "polyline_chain",
        })
    return arcs


def is_clockwise(points, fit):
    total = 0.0
    for index in range(len(points) - 1):
        a1 = math.atan2(points[index][1] - fit["cy"], points[index][0] - fit["cx"])
        a2 = math.atan2(points[index + 1][1] - fit["cy"], points[index + 1][0] - fit["cx"])
        delta = math.atan2(math.sin(a2 - a1), math.cos(a2 - a1))
        total += delta
    return total < 0


def arc_polyline(arc, steps=18):
    points = []
    a0 = math.radians(arc["a0"])
    a1 = math.radians(arc["a1"])
    if arc.get("closed"):
        a1 = a0 + math.radians(arc["sweepDeg"])
    for index in range(steps + 1):
        angle = a0 + (a1 - a0) * index / steps
        points.append((arc["cx"] + arc["r"] * math.cos(angle),
                       arc["cy"] + arc["r"] * math.sin(angle)))
    return points


def trace_loops(lines, arcs, extra_segments, min_area_pt2=8.0):
    """
    半边走（planar face traversal）追踪闭合环。

    只保留「简单环」（顶点不重复），天然过滤掉环形面的非简单游走；
    同一组边正反两个方向只保留一次。返回 (loops, openEdgeCount)
    """
    snapper = VertexSnapper(0.55)

    def vertex(x, y):
        return snapper.snap(x, y)

    edges = []
    for line in lines:
        v0 = vertex(line["x1"], line["y1"])
        v1 = vertex(line["x2"], line["y2"])
        if v0 == v1:
            continue
        edges.append({"v0": v0, "v1": v1, "points": [(line["x1"], line["y1"]), (line["x2"], line["y2"])],
                      "kind": "line"})
    for arc in arcs:
        polyline = arc_polyline(arc)
        first = arc["points"][0] if arc.get("points") else polyline[0]
        last = arc["points"][-1] if arc.get("points") else polyline[-1]
        v0 = vertex(first[0], first[1])
        v1 = vertex(last[0], last[1])
        if arc.get("closed"):
            v1 = v0
        if v0 == v1 and not arc.get("closed"):
            continue
        edges.append({"v0": v0, "v1": v1, "points": polyline, "kind": "arc"})
    for segment in extra_segments:
        v0 = vertex(segment["x1"], segment["y1"])
        v1 = vertex(segment["x2"], segment["y2"])
        if v0 == v1:
            continue
        edges.append({"v0": v0, "v1": v1,
                      "points": [(segment["x1"], segment["y1"]), (segment["x2"], segment["y2"])],
                      "kind": "segment"})
    if not edges:
        return [], 0
    outgoing = defaultdict(list)
    for edge_index, edge in enumerate(edges):
        points = edge["points"]
        x1, y1 = points[0]
        x2, y2 = points[-1]
        if edge["kind"] == "arc" and edge["v0"] == edge["v1"]:
            # 整圆：用采样首尾射线作为两个方向
            outgoing[edge["v0"]].append({"edge": edge_index, "direction": 0, "angle": 0.0})
            outgoing[edge["v0"]].append({"edge": edge_index, "direction": 1, "angle": math.pi})
            continue
        angle = math.atan2(y2 - y1, x2 - x1)
        outgoing[edge["v0"]].append({"edge": edge_index, "direction": 0, "angle": angle})
        outgoing[edge["v1"]].append({"edge": edge_index, "direction": 1,
                                     "angle": math.atan2(y1 - y2, x1 - x2)})
    for key in outgoing:
        outgoing[key].sort(key=lambda item: item["angle"])
    position_of = {}
    for key, items in outgoing.items():
        for position, item in enumerate(items):
            position_of[(key, item["edge"], item["direction"])] = position

    def arrive_vertex(edge_index, direction):
        edge = edges[edge_index]
        return edge["v1"] if direction == 0 else edge["v0"]

    def next_half(half):
        edge_index, direction = half
        arrival = arrive_vertex(edge_index, direction)
        reverse = (edge_index, 1 - direction)
        position = position_of.get((arrival, reverse[0], reverse[1]))
        if position is None:
            return None
        items = outgoing[arrival]
        item = items[(position - 1) % len(items)]
        return (item["edge"], item["direction"])

    visited = set()
    loops = []
    closed_edges = set()
    for edge_index in range(len(edges)):
        for direction in (0, 1):
            start_half = (edge_index, direction)
            if start_half in visited:
                continue
            cycle = []
            half = start_half
            guard = 0
            while guard < 5000:
                guard += 1
                if half in visited and half != start_half:
                    cycle = None
                    break
                visited.add(half)
                cycle.append(half)
                half = next_half(half)
                if half is None:
                    cycle = None
                    break
                if half == start_half:
                    break
            if not cycle:
                continue
            # 顶点序列（用于简单环判定）
            vertex_sequence = []
            for cycle_edge, cycle_direction in cycle:
                edge = edges[cycle_edge]
                vertex_sequence.append(edge["v0"] if cycle_direction == 0 else edge["v1"])
            if len(set(vertex_sequence)) != len(vertex_sequence):
                continue
            points = []
            for cycle_edge, cycle_direction in cycle:
                edge = edges[cycle_edge]
                polyline = edge["points"] if cycle_direction == 0 else list(reversed(edge["points"]))
                if not points:
                    points.append(polyline[0])
                points.extend(polyline[1:])
            if len(points) > 2 and math.hypot(points[0][0] - points[-1][0],
                                              points[0][1] - points[-1][1]) < 0.6:
                points = points[:-1]
            if len(points) < 3:
                continue
            area = 0.0
            for index in range(len(points)):
                x1, y1 = points[index]
                x2, y2 = points[(index + 1) % len(points)]
                area += x1 * y2 - x2 * y1
            area /= 2.0
            if abs(area) < min_area_pt2:
                continue
            loops.append({"points": points, "signedArea": area,
                          "edges": [cycle_edge for cycle_edge, _direction in cycle],
                          "kind": "trace"})
            for cycle_edge, _direction in cycle:
                closed_edges.add(cycle_edge)
    unique = []
    seen = set()
    for loop in loops:
        key = tuple(sorted(loop["edges"]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(loop)
    unique.sort(key=lambda loop: abs(loop["signedArea"]), reverse=True)
    open_count = len(edges) - len(closed_edges)
    return unique, open_count


def hatch_score(thin_segments, bbox):
    """
    剖面线评分：视图内 45°/135° 细线的数量与密度
    """
    x0, y0, x1, y1 = bbox
    diagonal = math.hypot(x1 - x0, y1 - y0)
    if diagonal <= 1.0:
        return {"score": 0.0, "count": 0, "angle": None, "lengthPt": 0.0}
    total = 0
    hatched = 0
    hatched_length = 0.0
    angles = {}
    for segment in thin_segments:
        cx = (segment["x1"] + segment["x2"]) / 2.0
        cy = (segment["y1"] + segment["y2"]) / 2.0
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            continue
        length = math.hypot(segment["x2"] - segment["x1"], segment["y2"] - segment["y1"])
        total += 1
        angle = math.degrees(math.atan2(segment["y2"] - segment["y1"], segment["x2"] - segment["x1"])) % 180.0
        bucket = int(round(angle / 5.0)) * 5
        angles[bucket] = angles.get(bucket, 0) + 1
        if 30.0 <= angle <= 60.0 or 120.0 <= angle <= 150.0:
            hatched += 1
            hatched_length += length
    dominant = max(angles.items(), key=lambda item: item[1])[0] if angles else None
    if total == 0:
        return {"score": 0.0, "count": 0, "angle": None, "lengthPt": 0.0}
    fraction = hatched / float(total)
    density = hatched_length / max(1.0, diagonal * 2.0)
    family_ok = dominant is not None and (30 <= dominant <= 60 or 120 <= dominant <= 150)
    score = 0.0
    if family_ok and fraction >= 0.35 and hatched >= 6:
        score = min(1.0, 0.5 + 0.5 * min(1.0, density / 0.30))
    return {"score": round(score, 3), "count": hatched, "angle": dominant,
            "lengthPt": round(hatched_length, 2), "thinCount": total,
            "fraction": round(fraction, 3), "density": round(density, 3)}


def build_view_geometry(contour_segments, thin_segments, native_circles, bbox):
    """
    视图几何主入口。返回 raw pt 几何（lines/arcs/circles/loops/hatch）
    """
    lengths = [math.hypot(segment["x2"] - segment["x1"], segment["y2"] - segment["y1"])
               for segment in contour_segments]
    long_indices = [index for index, length in enumerate(lengths) if length > SHORT_SEGMENT_PT]
    short_indices = [index for index, length in enumerate(lengths) if length <= SHORT_SEGMENT_PT]
    straight_lines = []
    if long_indices:
        long_segments = [contour_segments[index] for index in long_indices]
        for group in merge_collinear(long_segments):
            group["members"] = [long_indices[local] for local in group["members"]]
            group["segIndex"] = group["members"][0]
            straight_lines.append(group)
    chains = chain_short_segments(contour_segments, short_indices)
    arcs = []
    leftover = []
    extra_lines = []
    for chain_index, chain in enumerate(chains):
        points = chain["points"]
        arc = None
        if len(points) >= 4:
            fit = fit_circle(points if not chain["closed"] else points[:-1])
            if fit and fit["r"] >= MIN_ARC_R_PT and fit["rms"] <= max(0.06, fit["r"] * ARC_RMS_RATIO) \
                    and fit["sweep"] >= math.radians(12):
                start_angle = math.atan2(points[0][1] - fit["cy"], points[0][0] - fit["cx"])
                end_angle = math.atan2(points[-1][1] - fit["cy"], points[-1][0] - fit["cx"])
                if chain["closed"]:
                    start_angle = 0.0
                    end_angle = math.degrees(fit["sweep"])
                else:
                    direction = 1.0 if not is_clockwise(points, fit) else -1.0
                    start_angle = math.degrees(start_angle)
                    end_angle = start_angle + math.degrees(fit["sweep"]) * direction
                arc = {
                    "cx": fit["cx"], "cy": fit["cy"], "r": fit["r"],
                    "a0": round(start_angle, 2), "a1": round(end_angle, 2),
                    "closed": bool(chain["closed"]), "sweepDeg": round(math.degrees(fit["sweep"]), 2),
                    "rms": round(fit["rms"], 4), "width": chain["width"],
                    "points": points, "source": "polyline_chain", "chainIndex": chain_index,
                }
        if arc is not None:
            arcs.append(arc)
        else:
            # 尝试直线拟合（短链被拆碎的长边）
            first = (contour_segments[chain["globalIndices"][0]]["x1"],
                     contour_segments[chain["globalIndices"][0]]["y1"])
            last = (contour_segments[chain["globalIndices"][-1]]["x2"],
                    contour_segments[chain["globalIndices"][-1]]["y2"])
            length = math.hypot(last[0] - first[0], last[1] - first[1])
            max_deviation = 0.0
            if length > 0.5:
                ux, uy = (last[0] - first[0]) / length, (last[1] - first[1]) / length
                for x, y in points:
                    deviation = abs(ux * (y - first[1]) - uy * (x - first[0]))
                    max_deviation = max(max_deviation, deviation)
            if length > 0.5 and max_deviation <= 0.3:
                extra_lines.append({"x1": first[0], "y1": first[1], "x2": last[0], "y2": last[1],
                                    "w": chain["width"], "merged": len(chain["segments"]),
                                    "segIndex": chain["globalIndices"][0],
                                    "members": chain["globalIndices"]})
            else:
                for index in chain["globalIndices"]:
                    leftover.append(contour_segments[index])
    straight_lines.extend(extra_lines)
    circles = []
    for native in native_circles:
        if native.get("closed"):
            circles.append({"cx": native["cx"], "cy": native["cy"], "r": native["r"],
                            "source": "native", "width": native["w"],
                            "rms": native.get("rms", 0.0)})
    for arc in arcs:
        if arc.get("closed") and arc["r"] > MIN_ARC_R_PT:
            circles.append({"cx": arc["cx"], "cy": arc["cy"], "r": arc["r"],
                            "source": "fit", "width": arc["width"], "rms": arc["rms"]})
    # 去重圆
    unique_circles = []
    for circle in sorted(circles, key=lambda item: item["r"], reverse=True):
        duplicate = False
        for other in unique_circles:
            if (abs(circle["cx"] - other["cx"]) <= max(0.4, 0.03 * other["r"]) and
                    abs(circle["cy"] - other["cy"]) <= max(0.4, 0.03 * other["r"]) and
                    abs(circle["r"] - other["r"]) <= max(0.4, 0.05 * other["r"])):
                duplicate = True
                break
        if not duplicate:
            unique_circles.append(circle)
    open_arcs = [arc for arc in arcs if not arc.get("closed")]
    loops_raw, open_edge_count = trace_loops(straight_lines, arcs, leftover)
    loops = []
    for index, loop in enumerate(loops_raw):
        points = simplify_points(loop["points"], tolerance=0.30)
        if len(points) < 3:
            continue
        simplify_area = abs(polygon_area(points))
        loops.append({
            "points": points,
            "areaPt2": abs(loop["signedArea"]),
            "simplifyAreaPt2": simplify_area,
            "signedArea": loop["signedArea"],
            "kind": "outer",
            "closed": True,
            "source": "trace",
            "vertexCount": len(loop["points"]),
        })
    # 几何去重（同一条轮廓可能被行程多次）
    deduped = []
    seen_loops = set()
    for loop in loops:
        points = loop["points"]
        cx = sum(point[0] for point in points) / len(points)
        cy = sum(point[1] for point in points) / len(points)
        key = (round(loop["areaPt2"], 1), round(cx, 1), round(cy, 1))
        if key in seen_loops:
            continue
        seen_loops.add(key)
        deduped.append(loop)
    loops = deduped
    # 外轮廓/内孔：同组件内最大面积为外轮廓（近似：面积最大者为 outer，包含关系判定）
    if loops:
        loops.sort(key=lambda loop: loop["areaPt2"], reverse=True)
        for index, loop in enumerate(loops):
            loop["kind"] = "outer"
        for index, loop in enumerate(loops):
            for outer_index in range(index):
                if point_in_polygon(loop["points"][0], loops[outer_index]["points"]):
                    loop["kind"] = "inner"
                    loop["parentIndex"] = outer_index
                    break
        # 每个组件只保留最大的 outer
        outer_seen = []
        for loop in loops:
            if loop["kind"] == "outer":
                outer_seen.append(loop)
    hatch = hatch_score(thin_segments, bbox)
    return {
        "lines": straight_lines,
        "arcs": open_arcs,
        "circles": unique_circles,
        "loops": loops,
        "openEdgeCount": open_edge_count,
        "hatch": hatch,
        "stats": {
            "rawContourSegments": len(contour_segments),
            "leftoverSegments": len(leftover),
            "mergedLines": len(straight_lines),
            "arcs": len(open_arcs),
            "circles": len(unique_circles),
            "loops": len(loops),
        },
    }


def polygon_area(points):
    total = 0.0
    for index in range(len(points)):
        x1, y1 = points[index]
        x2, y2 = points[(index + 1) % len(points)]
        total += x1 * y2 - x2 * y1
    return total / 2.0


def point_in_polygon(point, polygon):
    x, y = point
    inside = False
    count = len(polygon)
    for index in range(count):
        x1, y1 = polygon[index]
        x2, y2 = polygon[(index + 1) % count]
        if (y1 > y) != (y2 > y):
            ratio = (y - y1) / (y2 - y1) if abs(y2 - y1) > 1e-12 else 0.0
            if x < x1 + ratio * (x2 - x1):
                inside = not inside
    return inside
