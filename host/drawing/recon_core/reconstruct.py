"""
cad-ir/v1 -> 3D 重建（cad-recon/v1）+ HLR 重投影校验。

策略注册表（auto 模式全部尝试、按指标选优，并列时按优先级）：
1. section_sweep       剖面/侧视截面（L/U/Z 折弯截面、板厚轮廓）沿长度方向扫掠/拉伸
2. multi_view_boolean  正/俯/侧三视图轮廓分别正交拉伸后 BRep 求交（有台阶/缺口零件）
3. profile_extrude     单视图外轮廓 + 内孔沿法向拉伸（板件/垫片/法兰）
4. hollow_profile      同一视图内外轮廓同心拉伸后布尔差（口型管/管堵/套）
5. revolve             圆视图 + 配对视图长度 -> 回转体（轴/套/管）

厚度/长度来源优先级（写进 assumptions）：
配对侧视/俯视的非共享尺寸 > 尺寸标注（t=/厚/板厚/THK/线性尺寸）> 标题栏材料 T1.0 > 默认 1.0（needsReview）

孔：视图内轮廓圆/闭合槽 -> 沿该视图法向打穿；同心圆按「小孔通孔 + 大孔沉孔(0.45×局部深度)」处理，
并在 assumptions / needsReview 里说明。

CLI:
python3 reconstruct.py --ir D/ir.json --outdir D/recon [--strategy auto] [--truth truth.step]
最后一行：CORE_RECON_RESULT {json}
"""
from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import traceback

import numpy as np

CORE_DIR = os.path.dirname(os.path.abspath(__file__))
COMMON_DIR = os.path.normpath(os.path.join(CORE_DIR, '..', 'common'))
for path in (CORE_DIR, COMMON_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import core_utils as U  # noqa: E402
import reproject  # noqa: E402
import view_roles  # noqa: E402

try:
    from ir_utils import load_ir  # noqa: E402
except Exception:  # noqa: BLE001
    def load_ir(path):
        return U.load_json(path)

DEFAULT_THICKNESS_MM = 1.0


# 几何内核 基础

def pnt(point3d):
    from OCP.gp import gp_Pnt
    return gp_Pnt(float(point3d[0]), float(point3d[1]), float(point3d[2]))


def vec(vector3d):
    from OCP.gp import gp_Vec
    return gp_Vec(float(vector3d[0]), float(vector3d[1]), float(vector3d[2]))


def wire_from_points(points2d, origin, u_axis, v_axis):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakePolygon
    polygon = BRepBuilderAPI_MakePolygon()
    for point in points2d:
        x = origin[0] + u_axis[0] * float(point[0]) + v_axis[0] * float(point[1])
        y = origin[1] + u_axis[1] * float(point[0]) + v_axis[1] * float(point[1])
        z = origin[2] + u_axis[2] * float(point[0]) + v_axis[2] * float(point[1])
        polygon.Add(pnt((x, y, z)))
    polygon.Close()
    return polygon.Wire()


def face_from_points(points2d, origin, u_axis, v_axis):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    wire = wire_from_points(points2d, origin, u_axis, v_axis)
    face = BRepBuilderAPI_MakeFace(wire).Face()
    return face


def make_edge_line(point_a, point_b):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    return BRepBuilderAPI_MakeEdge(pnt(point_a), pnt(point_b)).Edge()


def plane_normal(u_axis, v_axis):
    return (u_axis[1] * v_axis[2] - u_axis[2] * v_axis[1],
            u_axis[2] * v_axis[0] - u_axis[0] * v_axis[2],
            u_axis[0] * v_axis[1] - u_axis[1] * v_axis[0])


def make_edge_arc(center3d, normal3d, radius, point_a, point_b):
    """
    圆心 + 法向 + 起终点 -> 圆弧边（沿法向右手方向从 A 到 B）
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir
    circle = gp_Circ(gp_Ax2(pnt(center3d), gp_Dir(float(normal3d[0]), float(normal3d[1]), float(normal3d[2]))),
                     float(radius))
    return BRepBuilderAPI_MakeEdge(circle, pnt(point_a), pnt(point_b)).Edge()


def make_edge_circle(center3d, normal3d, radius, point3d):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir
    circle = gp_Circ(gp_Ax2(pnt(center3d), gp_Dir(float(normal3d[0]), float(normal3d[1]), float(normal3d[2]))),
                     float(radius))
    return BRepBuilderAPI_MakeEdge(circle, pnt(point3d), pnt(point3d)).Edge()


def point3dValue(point2d, origin, u_axis, v_axis):
    return (origin[0] + u_axis[0] * float(point2d[0]) + v_axis[0] * float(point2d[1]),
            origin[1] + u_axis[1] * float(point2d[0]) + v_axis[1] * float(point2d[1]),
            origin[2] + u_axis[2] * float(point2d[0]) + v_axis[2] * float(point2d[1]))


def match_arc(point_a, point_b, view_arcs, tolerance=0.03):
    """
    判断两点是否落在视图某条原生圆弧上；返回 (arc, mid_angle_ok)
    """
    for arc in view_arcs or []:
        radius = float(arc['r'])
        if radius <= 1e-6:
            continue
        da = abs(math.hypot(point_a[0] - float(arc['cx']), point_a[1] - float(arc['cy'])) - radius)
        db = abs(math.hypot(point_b[0] - float(arc['cx']), point_b[1] - float(arc['cy'])) - radius)
        if da > tolerance or db > tolerance:
            continue
        angle_a = math.degrees(math.atan2(point_a[1] - float(arc['cy']), point_a[0] - float(arc['cx'])))
        angle_b = math.degrees(math.atan2(point_b[1] - float(arc['cy']), point_b[0] - float(arc['cx'])))
        sweep = (float(arc['a1']) - float(arc['a0'])) % 360.0
        a0 = float(arc['a0']) % 360.0
        for angle in (angle_a, angle_b):
            delta = (angle - a0) % 360.0
            if delta > sweep + 0.5 and delta < 360.0 - 0.5:
                return None
        return arc
    return None


def label_key(label):
    return id(label) if label is not None else ('line',)


def wire_from_loop(points2d, origin, u_axis, v_axis, view_arcs=None):
    """
    用「直线 + 视图原生圆弧」构造 3D 平面 wire（减少面数、提高精度）。

    连续落在同一条原生圆弧上的边合并为一段圆弧；连续共线边合并为一段直线；
    遇到拐点/不同圆弧则断开
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeWire
    count = len(points2d)
    if count < 3:
        raise RuntimeError('轮廓点太少：%d' % count)
    labels = [match_arc(points2d[index], points2d[(index + 1) % count], view_arcs)
              for index in range(count)]
    # 从标签边界开始，保证一个圆弧/直线组不会被环起点切开
    start = 0
    for index in range(count):
        if label_key(labels[index]) != label_key(labels[(index - 1) % count]):
            start = index
            break
    edges = []
    index = start
    done = 0
    while done < count:
        label = labels[index]
        key = label_key(label)
        run_points = [points2d[index]]
        cursor = index
        while done < count and label_key(labels[cursor]) == key:
            run_points.append(points2d[(cursor + 1) % count])
            cursor = (cursor + 1) % count
            done += 1
            if cursor == start:
                break
        if len(run_points) >= 2:
            if label is not None:
                arc = label
                normal = plane_normal(u_axis, v_axis)
                center3d = point3dValue((float(arc['cx']), float(arc['cy'])), origin, u_axis, v_axis)
                try:
                    edges.append(make_edge_arc(center3d, normal, float(arc['r']),
                                                point3dValue(run_points[0], origin, u_axis, v_axis),
                                                point3dValue(run_points[-1], origin, u_axis, v_axis)))
                except Exception:  # noqa: BLE001
                    # 圆弧与 loop 点不严格对应（PDF 常见）：回退为折线
                    for first, second in zip(run_points, run_points[1:]):
                        edges.append(make_edge_line(point3dValue(first, origin, u_axis, v_axis),
                                                     point3dValue(second, origin, u_axis, v_axis)))
            else:
                # 直线组：按方向变化再拆分为多段直线
                start_point = run_points[0]
                previous_direction = None
                for first, second in zip(run_points, run_points[1:]):
                    direction = (second[0] - first[0], second[1] - first[1])
                    length = math.hypot(direction[0], direction[1]) or 1.0
                    direction = (direction[0] / length, direction[1] / length)
                    if previous_direction is None:
                        previous_direction = direction
                        start_point = first
                        continue
                    dot = previous_direction[0] * direction[0] + previous_direction[1] * direction[1]
                    if dot < 0.99999:
                        edges.append(make_edge_line(point3dValue(start_point, origin, u_axis, v_axis),
                                                     point3dValue(first, origin, u_axis, v_axis)))
                        start_point = first
                    previous_direction = direction
                if start_point != run_points[-1]:
                    edges.append(make_edge_line(point3dValue(start_point, origin, u_axis, v_axis),
                                                 point3dValue(run_points[-1], origin, u_axis, v_axis)))
        index = cursor
        if index == start and done >= count:
            break
    if not edges:
        raise RuntimeError('轮廓 wire 为空')
    wire_builder = BRepBuilderAPI_MakeWire()
    for edge in edges:
        wire_builder.Add(edge)
    wire_builder.Build()
    if not wire_builder.IsDone():
        raise RuntimeError('轮廓 wire 不闭合（可能端点未精确吸附）')
    return wire_builder.Wire()


def face_from_loop(points2d, origin, u_axis, v_axis, view_arcs=None):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    wire = wire_from_loop(points2d, origin, u_axis, v_axis, view_arcs=view_arcs)
    return BRepBuilderAPI_MakeFace(wire).Face()


def face_from_region(region, origin, u_axis, v_axis, view_arcs=None, normal3d=None):
    """
    外轮廓 + 内孔（圆孔用真圆边）-> 带孔平面 Face；圆弧/wire 失败自动降级为折线
    """
    try:
        face = face_from_loop(region['outer'], origin, u_axis, v_axis, view_arcs=view_arcs)
    except Exception:  # noqa: BLE001
        face = face_from_points(region['outer'], origin, u_axis, v_axis)
    meta = region.get('holeMeta') or []
    for index, hole in enumerate(region['holes']):
        hole_info = meta[index] if index < len(meta) else {}
        circle = hole_info.get('circle')
        try:
            if hole_info.get('source') == 'circle' and circle and normal3d is not None:
                hole_face = face_from_circle(float(circle['cx']), float(circle['cy']),
                                              float(circle['r']), origin, u_axis, v_axis, normal3d)
            else:
                try:
                    hole_face = face_from_loop(hole, origin, u_axis, v_axis, view_arcs=view_arcs)
                except Exception:  # noqa: BLE001
                    hole_face = face_from_points(hole, origin, u_axis, v_axis)
            face = cut(face, hole_face)
        except Exception:  # noqa: BLE001
            # 退化内孔：用多边形兜底
            try:
                hole_face = face_from_points(hole, origin, u_axis, v_axis)
                face = cut(face, hole_face)
            except Exception:  # noqa: BLE001
                pass
    return face


def face_from_circle(cx, cy, radius, origin, u_axis, v_axis, normal3d):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    center2d = (cx, cy)
    point2d = (cx + radius, cy)
    circle_center = point3dValue(center2d, origin, u_axis, v_axis)
    circle_point = point3dValue(point2d, origin, u_axis, v_axis)
    edge = make_edge_circle(circle_center, normal3d, radius, circle_point)
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeWire
    wire_builder = BRepBuilderAPI_MakeWire()
    wire_builder.Add(edge)
    return BRepBuilderAPI_MakeFace(wire_builder.Wire()).Face()


def cut(shape, tool):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    operation = BRepAlgoAPI_Cut(shape, tool)
    operation.Build()
    if not operation.IsDone():
        raise RuntimeError('布尔差失败')
    return operation.Shape()


def common(shapes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    result = shapes[0]
    for shape in shapes[1:]:
        operation = BRepAlgoAPI_Common(result, shape)
        operation.Build()
        if not operation.IsDone():
            raise RuntimeError('布尔交失败')
        result = operation.Shape()
    return result


def fuse(*shapes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    if len(shapes) == 1 and isinstance(shapes[0], (list, tuple)):
        shapes = tuple(shapes[0])
    result = shapes[0]
    for shape in shapes[1:]:
        operation = BRepAlgoAPI_Fuse(result, shape)
        operation.Build()
        if not operation.IsDone():
            raise RuntimeError('布尔并失败')
        result = operation.Shape()
    return result


def prismValue(face, extrude_vector):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    return BRepPrimAPI_MakePrism(face, vec(extrude_vector)).Shape()


def cylinder(center, axis, radius, length, negative=False):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir
    direction = gp_Dir(float(axis[0]), float(axis[1]), float(axis[2]))
    ax2 = gp_Ax2(pnt(center), direction)
    if negative:
        ax2 = gp_Ax2(pnt((center[0] - axis[0] * length, center[1] - axis[1] * length,
                           center[2] - axis[2] * length)), direction)
    return BRepPrimAPI_MakeCylinder(ax2, float(radius), float(length)).Shape()


def transform(shape, translation=(0, 0, 0), rotation_axis=None, angle_deg=0.0):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Ax1, gp_Pnt, gp_Trsf, gp_Vec
    trsf = gp_Trsf()
    if rotation_axis is not None:
        trsf.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Vec(*[float(v) for v in rotation_axis])),
                         math.radians(angle_deg))
    elif translation != (0, 0, 0):
        trsf.SetTranslation(gp_Vec(*[float(v) for v in translation]))
    operation = BRepBuilderAPI_Transform(shape, trsf, True)
    operation.Build()
    return operation.Shape()


def shape_valid(shape):
    from OCP.BRepCheck import BRepCheck_Analyzer
    try:
        return bool(BRepCheck_Analyzer(U.occ(shape)).IsValid())
    except Exception:  # noqa: BLE001
        return False


def solid_count(shape):
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    explorer = TopExp_Explorer(U.occ(shape), TopAbs_SOLID)
    count = 0
    while explorer.More():
        count += 1
        explorer.Next()
    return count


def edge_count(shape):
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    explorer = TopExp_Explorer(U.occ(shape), TopAbs_EDGE)
    count = 0
    while explorer.More():
        count += 1
        explorer.Next()
    return count


def face_count(shape):
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    explorer = TopExp_Explorer(U.occ(shape), TopAbs_FACE)
    count = 0
    while explorer.More():
        count += 1
        explorer.Next()
    return count


def unify(shape):
    return clean_shape(shape)[0]


def clean_shape(shape, rounds=3):
    """
    合并同域面/边、修复碎片：UnifySameDomain + ShapeFix，返回 (shape, faceCountBefore, faceCountAfter)
    """
    before = face_count(shape)
    current = shape
    for _ in range(max(1, rounds)):
        try:
            from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
            upgrader = ShapeUpgrade_UnifySameDomain(U.occ(current), True, True, True)
            try:
                upgrader.SetLinearTolerance(1e-3)
                upgrader.SetAngularTolerance(1e-3)
            except Exception:  # noqa: BLE001
                pass
            upgrader.Build()
            candidate = upgrader.Shape()
            if solid_count(candidate) >= 1:
                current = candidate
        except Exception:  # noqa: BLE001
            pass
        try:
            from OCP.ShapeFix import ShapeFix_Shape
            fixer = ShapeFix_Shape(U.occ(current))
            fixer.Perform()
            candidate = fixer.Shape()
            if solid_count(candidate) >= 1:
                current = candidate
        except Exception:  # noqa: BLE001
            pass
    return current, before, face_count(current)


# 视图/轮廓工具


def loop_points(loop):
    return [(float(point[0]), float(point[1])) for point in loop.get('points') or []]


def normalize_ring(ring, close=True):
    points = []
    for point in ring:
        x, y = float(point[0]), float(point[1])
        if points and math.hypot(x - points[-1][0], y - points[-1][1]) < 1e-9:
            continue
        points.append((x, y))
    if len(points) >= 2 and math.hypot(points[0][0] - points[-1][0], points[0][1] - points[-1][1]) < 1e-9:
        points = points[:-1]
    return points


def ring_area(points):
    total = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        total += x1 * y2 - x2 * y1
    return total / 2.0


def orient_ccw(points):
    return points if ring_area(points) >= 0 else list(reversed(points))


def loop_bbox(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def point_in_ring(x, y, ring):
    return U.point_in_polygon(x, y, ring)


def view_loops(view, kind=None):
    loops = view.get('loops') or []
    result = []
    for loop in loops:
        if not isinstance(loop, dict):
            continue
        if kind is not None and loop.get('kind') != kind:
            continue
        points = normalize_ring(loop_points(loop))
        if len(points) < 3:
            continue
        result.append({**loop, 'points': points})
    return result


def outer_regions(view):
    """
    外轮廓 + 其内孔：返回 [{'outer':pts,'holes':[pts...],'kind':...}]
    """
    outer_loops = view_loops(view, 'outer')
    inner_loops = view_loops(view, 'inner')
    regions = []
    for outer in outer_loops:
        ring = orient_ccw(outer['points'])
        holes = []
        hole_meta = []
        for inner in inner_loops:
            cx = sum(point[0] for point in inner['points']) / len(inner['points'])
            cy = sum(point[1] for point in inner['points']) / len(inner['points'])
            if point_in_ring(cx, cy, ring):
                holes.append(orient_ccw(inner['points']))
                hole_meta.append({'source': inner.get('source'), 'circle': inner.get('circle')})
        regions.append({'outer': ring, 'holes': holes, 'holeMeta': hole_meta,
                        'kind': outer.get('kind'), 'source': outer.get('source'),
                        'island': outer.get('island', False), 'areaMm2': outer.get('areaMm2')})
    if not regions:
        # 退化：只有圆
        circles = view.get('circles') or []
        if circles:
            circle = max(circles, key=lambda item: float(item['r']))
            radius = float(circle['r'])
            if radius * 2.0 >= min((view.get('bboxMm') or [0, 0, 1, 1])[2],
                                   (view.get('bboxMm') or [0, 0, 1, 1])[3]) * 0.6:
                ring = [(float(circle['cx']) + radius * math.cos(2 * math.pi * index / 72),
                         float(circle['cy']) + radius * math.sin(2 * math.pi * index / 72))
                        for index in range(72)]
                regions.append({'outer': ring, 'holes': [], 'kind': 'outer',
                                'source': 'circle', 'island': False, 'areaMm2': math.pi * radius ** 2})
    return regions


def view_size(view):
    bbox = view.get('bboxMm') or [0, 0, 0, 0]
    return float(bbox[2]) - float(bbox[0]), float(bbox[3]) - float(bbox[1])


def best_view(ir, role=None, allow_fallback=True):
    if role:
        view = view_roles.paired_view(ir, role)
        if view is not None:
            return view
        candidates = view_roles.views_by_role(ir, role)
        if candidates:
            return candidates[0]
        if not allow_fallback:
            return None
    # 取环面积最大的 silhouette 视图
    best = None
    best_score = -1
    for view in ir.get('views') or []:
        if view.get('role') in ('iso', 'table', 'title-block', 'detail'):
            continue
        regions = outer_regions(view)
        score = sum(abs(ring_area(region['outer'])) for region in regions)
        if score > best_score:
            best_score = score
            best = view
    return best


def side_viewValue(ir):
    for role in ('right', 'left', 'section'):
        view = view_roles.paired_view(ir, role)
        if view is not None:
            return view, role
    for role in ('right', 'left', 'section'):
        candidates = view_roles.views_by_role(ir, role)
        if candidates:
            return candidates[0], role
    return None, None


def top_viewValue(ir):
    return best_view(ir, 'top', allow_fallback=False)


def is_round_view(view):
    circles = view.get('circles') or []
    if not circles:
        return None
    bbox = view.get('bboxMm') or [0, 0, 1, 1]
    width, height = float(bbox[2]) - float(bbox[0]), float(bbox[3]) - float(bbox[1])
    span = min(width, height)
    for circle in sorted(circles, key=lambda item: -float(item['r'])):
        radius = float(circle['r'])
        if radius * 2.0 >= span * 0.7:
            return circle
    return None


# 厚度/长度推断


def dimension_thickness(ir):
    """
    尺寸标注 / 标题栏里的板厚线索。返回 (value, source) 或 (None, None)
    """
    candidates = []
    title = ir.get('title') or {}
    if title.get('thicknessMm'):
        candidates.append((float(title['thicknessMm']), '标题栏材料 %s' % (title.get('material') or '')))
    for view in ir.get('views') or []:
        for dimension in view.get('dimensions') or []:
            if dimension.get('kind') == 'thickness' and dimension.get('valueMm'):
                candidates.append((float(dimension['valueMm']), '视图 %s 板厚标注「%s」'
                                   % (view.get('id'), dimension.get('text') or '')))
    for candidate in candidates:
        if 0.05 <= candidate[0] <= 50:
            return candidate
    return None, None


def profile_thickness(ir, front_view):
    """
    profile_extrude 的厚度来源（优先级：配对侧视 > 尺寸标注 > 默认）
    """
    assumptions = []
    front_w, front_h = view_size(front_view) if front_view else (0.0, 0.0)
    side_view, side_role = side_viewValue(ir)
    if side_view is not None:
        side_w, side_h = view_size(side_view)
        if front_h and abs(side_h - front_h) <= max(1.0, front_h * 0.05):
            if 0.02 < side_w < min(front_w, front_h):
                assumptions.append('厚度 %.2f mm 取自 %s 视图宽度（与正视高度平齐，侧视另一方向即厚度）'
                                   % (side_w, side_view.get('id')))
                return round(side_w, 4), assumptions
        if side_w and abs(side_w - front_w) <= max(1.0, front_w * 0.05):
            if 0.02 < side_h < min(front_w, front_h):
                assumptions.append('厚度 %.2f mm 取自 %s 视图高度' % (side_h, side_view.get('id')))
                return round(side_h, 4), assumptions
    top_view = top_viewValue(ir)
    if top_view is not None:
        top_w, top_h = view_size(top_view)
        if 0.02 < top_h < min(front_w, front_h) and abs(top_w - front_w) <= max(1.0, front_w * 0.05):
            assumptions.append('厚度 %.2f mm 取自俯视图高度（长对正，俯视窄边为厚度）' % top_h)
            return round(top_h, 4), assumptions
    value, source = dimension_thickness(ir)
    if value is not None:
        assumptions.append('厚度 %.2f mm 取自%s' % (value, source))
        return round(value, 4), assumptions
    assumptions.append('厚度取默认 %.2f mm（无侧视图/标注可依据，必须人工确认）' % DEFAULT_THICKNESS_MM)
    return DEFAULT_THICKNESS_MM, assumptions


def paired_dims(ir, front_view):
    """
    配对尺寸：返回 {'width','height','depth'} 与来源说明
    """
    front_w, front_h = view_size(front_view) if front_view else (0.0, 0.0)
    result = {'width': front_w, 'height': front_h, 'depth': None, 'sources': []}
    top_view = top_viewValue(ir)
    if top_view is not None:
        top_w, top_h = view_size(top_view)
        if abs(top_w - front_w) <= max(1.0, front_w * 0.05):
            result['depth'] = top_h
            result['sources'].append('深度 %.2f 取自俯视图高度（长对正）' % top_h)
    side_view, side_role = side_viewValue(ir)
    if side_view is not None:
        side_w, side_h = view_size(side_view)
        if abs(side_h - front_h) <= max(1.0, front_h * 0.05) and result['depth'] is None:
            result['depth'] = side_w
            result['sources'].append('深度 %.2f 取自 %s 视图宽度（高平齐）' % (side_w, side_view.get('id')))
        elif result['depth'] is not None and abs(side_w - result['depth']) > max(1.0, result['depth'] * 0.05):
            result['sources'].append('警告：%s 视图宽 %.2f 与俯视深度 %.2f 不一致'
                                     % (side_view.get('id'), side_w, result['depth']))
    if result['depth'] is None:
        value, source = dimension_thickness(ir)
        if value is not None:
            result['depth'] = value
            result['sources'].append('深度 %.2f 取自%s' % (value, source))
    return result


# 孔特征


def hole_candidates(view):
    """
    视图里可打的孔：圆（按同心分组）+ 内轮廓槽。返回 [{cx,cy,r,kind,group}]
    """
    circles = []
    for circle in view.get('circles') or []:
        radius = float(circle['r'])
        if radius <= 0.01:
            continue
        circles.append({'cx': float(circle['cx']), 'cy': float(circle['cy']), 'r': radius,
                        'source': circle.get('source', 'native'),
                        'role': circle.get('role', 'unknown')})
    # 同心分组
    groups = []
    for circle in sorted(circles, key=lambda item: -item['r']):
        for group in groups:
            if math.hypot(circle['cx'] - group[0]['cx'], circle['cy'] - group[0]['cy']) <= max(0.3, group[0]['r'] * 0.1):
                group.append(circle)
                break
        else:
            groups.append([circle])
    holes = []
    for group in groups:
        group.sort(key=lambda item: -item['r'])
        # 只保留确实在轮廓内部的
        holes.append({'cx': group[0]['cx'], 'cy': group[0]['cy'], 'r': group[0]['r'],
                      'kind': 'circle', 'group': [item['r'] for item in group]})
    # 非圆形内轮廓（槽/冲切开口）
    for loop in view_loops(view, 'inner'):
        points = loop['points']
        if loop.get('source') == 'circle':
            continue
        bbox = loop_bbox(points)
        width = bbox[2] - bbox[0]
        height = bbox[3] - bbox[1]
        if width < 0.2 or height < 0.2:
            continue
        holes.append({'points': points, 'kind': 'slot', 'cx': (bbox[0] + bbox[2]) / 2.0,
                      'cy': (bbox[1] + bbox[3]) / 2.0, 'r': max(width, height) / 2.0})
    return holes


def punch_holes(shape, view, role, params, assumptions, warnings):
    """
    把视图里的孔沿该视图法向打进实体。返回 (shape, punched list)
    """
    holes = hole_candidates(view)
    if not holes:
        return shape, []
    axes = reproject.ROLE_AXES.get(role)
    if axes is None:
        return shape, []
    bbox = U.shape_bbox(shape)
    if bbox is None:
        return shape, []
    size = bbox[0]
    depth = size[axes[1]] if role in ('front', 'back') else (
        size[axes[1]] if role in ('top', 'bottom') else size[axes[0]])
    punched = []
    # 线性方向：front/back -> Y；top/bottom -> Z；right/left -> X
    if role in ('front', 'back'):
        axis = (0.0, 1.0, 0.0)
        span = size[1]
        origin = [0.0, 0.0, 0.0]
        def place(item):
            return (item['cx'], 0.0, item['cy'])
    elif role in ('top', 'bottom'):
        axis = (0.0, 0.0, 1.0)
        span = size[2]
        def place(item):
            return (item['cx'], item['cy'], 0.0)
    else:
        axis = (1.0, 0.0, 0.0)
        span = size[0]
        def place(item):
            return (0.0, item['cx'], item['cy'])
    for item in holes:
        try:
            if item['kind'] == 'circle':
                group = item['group']
                smallest = group[-1]
                # 小孔通孔
                center = place(item)
                center = (center[0] - axis[0] * 0.5, center[1] - axis[1] * 0.5,
                          center[2] - axis[2] * 0.5)
                tool = cylinder(center, axis, smallest, span + 1.0)
                shape = cut(shape, tool)
                punched.append({'kind': 'circle', 'diameterMm': round(smallest * 2, 3),
                                'center': [round(value, 3) for value in place(item)],
                                'through': True})
                if len(group) > 1 and group[0] - group[-1] > 0.1:
                    # 大孔沉孔：从前表面吃入 0.45×局部深度
                    counterbore_depth = max(0.2, 0.45 * span)
                    center2 = place(item)
                    tool2 = cylinder(center2, axis, group[0], counterbore_depth + 0.2)
                    shape = cut(shape, tool2)
                    punched.append({'kind': 'counterbore', 'diameterMm': round(group[0] * 2, 3),
                                    'center': [round(value, 3) for value in center2],
                                    'depthMm': round(counterbore_depth, 3), 'through': False})
            else:
                # 槽/开口：内轮廓沿法向拉伸后布尔差
                points = item['points']
                if role in ('front', 'back'):
                    origin, u_axis, v_axis, extrude = (0, -0.5, 0), (1, 0, 0), (0, 0, 1), (0, span + 1.0, 0)
                elif role in ('top', 'bottom'):
                    origin, u_axis, v_axis, extrude = (0, 0, -0.5), (1, 0, 0), (0, 1, 0), (0, 0, span + 1.0)
                else:
                    origin, u_axis, v_axis, extrude = (-0.5, 0, 0), (0, 1, 0), (0, 0, 1), (span + 1.0, 0, 0)
                face = face_from_points(points, origin, u_axis, v_axis)
                tool = prismValue(face, extrude)
                shape = cut(shape, tool)
                punched.append({'kind': 'slot', 'center': [round(item['cx'], 3), round(item['cy'], 3)],
                                'through': True})
        except Exception as error:  # noqa: BLE001
            warnings.append('%s 视图孔特征打孔失败（%s）：%s'
                            % (view.get('id'), item.get('kind'), str(error)[:160]))
    return shape, punched


# 策略 1：profile_extrude


def plan_profile_extrude(ir):
    front = best_view(ir)
    if front is None:
        return {'ok': False, 'reason': '没有可用主视图'}
    regions = outer_regions(front)
    if not regions:
        return {'ok': False, 'reason': '主视图没有闭合外轮廓'}
    thickness, assumptions = profile_thickness(ir, front)
    holes = sum(len(region['holes']) for region in regions)
    return {
        'ok': True,
        'strategy': 'profile_extrude',
        'view': front,
        'regions': regions,
        'thicknessMm': thickness,
        'assumptions': assumptions,
        'reason': '主视图 %s %.1f×%.1f mm 有 %d 个闭合外轮廓/%d 个内孔；厚度 %.2f mm'
                  % (front.get('id'), view_size(front)[0], view_size(front)[1],
                     len(regions), holes, thickness),
    }


def build_profile_extrude(plan):
    shape = None
    view_arcs = plan['view'].get('arcs') or []
    for region in plan['regions']:
        face = face_from_region(region, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                 view_arcs=view_arcs, normal3d=(0.0, -1.0, 0.0))
        prism = prismValue(face, (0.0, plan['thicknessMm'], 0.0))
        shape = prism if shape is None else fuse(shape, prism)
    if shape is None:
        raise RuntimeError('profile_extrude 没有生成任何实体')
    assumptions = list(plan['assumptions'])
    warnings = []
    shape = unify(shape)
    shape, punched = punch_holes(shape, plan['view'], plan['view'].get('role') or 'front',
                                  {'thickness': plan['thicknessMm']}, assumptions, warnings)
    if punched:
        assumptions.append('主视图 %d 个圆/内轮廓按通孔处理（同心圆=小孔通孔+大孔沉孔 0.45×深度近似）'
                           % len(punched))
    return shape, {'punchedHoles': punched}, warnings, assumptions


# 策略 2：section_sweep


def cross_section_view(ir):
    """
    找截面视图：优先 section 角色；否则侧视图（外轮廓环数≥2 或长宽比大）
    """
    candidates = []
    for role in ('section',):
        for view in view_roles.views_by_role(ir, role):
            candidates.append((view, 'section'))
    for role in ('right', 'left'):
        view = view_roles.paired_view(ir, role)
        if view is not None:
            candidates.append((view, role))
    if not candidates:
        for view in ir.get('views') or []:
            if view.get('role') in ('iso', 'table', 'title-block'):
                continue
            width, height = view_size(view)
            if min(width, height) > 0 and max(width, height) / max(min(width, height), 1e-9) >= 4:
                candidates.append((view, 'unknown'))
    scored = []
    for view, role in candidates:
        regions = outer_regions(view)
        if not regions:
            continue
        width, height = view_size(view)
        score = len(regions) * 2 + (1 if role == 'section' else 0) + (1 if min(width, height) < 20 else 0)
        scored.append((score, view, role))
    if not scored:
        return None, None
    scored.sort(key=lambda item: -item[0])
    return scored[0][1], scored[0][2]


def plan_section_sweep(ir):
    section, section_role = cross_section_view(ir)
    if section is None:
        return {'ok': False, 'reason': '找不到截面/侧视图'}
    regions = outer_regions(section)
    if not regions:
        return {'ok': False, 'reason': '截面视图没有闭合轮廓'}
    section_w, section_h = view_size(section)
    front = best_view(ir)
    if front is None:
        return {'ok': False, 'reason': '没有主视图（无法确定长度方向）'}
    front_w, front_h = view_size(front)
    dims = paired_dims(ir, front)
    length = front_w
    length_axis = 'X'
    if section_role in ('right', 'left') and abs(section_h - front_h) <= max(1.0, front_h * 0.05):
        length = front_w
        length_axis = 'X'
    elif abs(section_w - front_w) <= max(1.0, front_w * 0.05):
        length = front_h
        length_axis = 'Z'
    elif dims.get('width'):
        length = dims['width']
    assumptions = ['截面轮廓取自 %s 视图（%s）：%d 个区域，截面 %.2f×%.2f mm；沿 %s 方向扫掠 %.2f mm'
                   % (section.get('id'), section_role, len(regions), section_w, section_h,
                      length_axis, length)]
    if section_role not in ('section',):
        assumptions.append('截面视图角色为 %s（非标注剖视），按侧视截面处理' % section_role)
    return {
        'ok': True,
        'strategy': 'section_sweep',
        'section': section,
        'sectionRole': section_role,
        'regions': regions,
        'lengthMm': round(length, 4),
        'lengthAxis': length_axis,
        'frontView': front,
        'depthMm': dims.get('depth'),
        'widthMm': dims.get('width'),
        'heightMm': dims.get('height'),
        'dimSources': dims.get('sources') or [],
        'assumptions': assumptions,
        'reason': '多层截面（%d 区域）沿长度方向扫掠，可正确保留折弯截面；需用主视图轮廓修剪外形'
                  % len(regions),
    }


def build_section_sweep(plan):
    section = plan['section']
    section_w, section_h = view_size(section)
    length = plan['lengthMm']
    axis = plan['lengthAxis']
    shape = None
    for region in plan['regions']:
        if axis == 'X':
            origin, u_axis, v_axis, extrude = (0.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (length, 0.0, 0.0)
        else:
            origin, u_axis, v_axis, extrude = (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 0.0, length)
        normal3d = (1.0, 0.0, 0.0) if axis == 'X' else (0.0, 1.0, 0.0)
        face = face_from_region(region, origin, u_axis, v_axis,
                                 view_arcs=section.get('arcs') or [], normal3d=normal3d)
        prism = prismValue(face, extrude)
        shape = prism if shape is None else fuse(shape, prism)
    if shape is None:
        raise RuntimeError('section_sweep 没有生成实体')
    warnings = []
    # 用主视图外轮廓沿深度方向拉伸来修剪（去掉缺口/轮廓差异）
    front = plan.get('frontView')
    if front is not None:
        regions = outer_regions(front)
        trim = None
        for region in regions:
            face = face_from_region(region, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                     view_arcs=front.get('arcs') or [], normal3d=(0.0, -1.0, 0.0))
            prism = prismValue(face, (0.0, max(section_w, 1.0) + 1.0, 0.0))
            trim = prism if trim is None else fuse(trim, prism)
        if trim is not None:
            try:
                shape = common([shape, trim])
            except Exception as error:  # noqa: BLE001
                warnings.append('主视图修剪失败（保留截面扫掠）：%s' % str(error)[:160])
    shape = unify(shape)
    assumptions = list(plan['assumptions'])
    # 打孔：优先主视图（板面孔），其次截面视图
    punched = []
    for view, role in ((plan.get('frontView'), 'front'), (section, plan.get('sectionRole') or 'section')):
        if view is None:
            continue
        if role == 'section':
            role = 'right' if abs(view_size(view)[1] - plan['heightMm']) <= 1.0 else role
        if role not in reproject.ROLE_AXES:
            continue
        try:
            shape, extra = punch_holes(shape, view, role, {}, assumptions, warnings)
            punched.extend(extra)
        except Exception as error:  # noqa: BLE001
            warnings.append('%s 视图打孔失败：%s' % (view.get('id'), str(error)[:160]))
    if punched:
        assumptions.append('孔按视图圆/内轮廓沿法向打穿（%d 个特征）' % len(punched))
    return shape, {'punchedHoles': punched}, warnings, assumptions


# 策略 3：multi_view_boolean


def raster_polys(regions, width_mm, height_mm, size, flip_x=False, flip_y=False):
    """
    把外轮廓多边形光栅化成 size×size 布尔网格（行=高度方向，列=宽度方向）
    """
    from PIL import Image, ImageDraw
    image = Image.new('L', (size, size), 0)
    draw = ImageDraw.Draw(image)
    for region in regions:
        points = [(float(p[0]), float(p[1])) for p in region['outer']]
        converted = []
        for x, y in points:
            if flip_x:
                x = width_mm - x
            if flip_y:
                y = height_mm - y
            converted.append((x / max(width_mm, 1e-9) * (size - 1),
                              (1.0 - y / max(height_mm, 1e-9)) * (size - 1)))
        if len(converted) >= 3:
            draw.polygon(converted, fill=255)
        for hole in region['holes']:
            points = [(float(p[0]), float(p[1])) for p in hole]
            converted = []
            for x, y in points:
                if flip_x:
                    x = width_mm - x
                if flip_y:
                    y = height_mm - y
                converted.append((x / max(width_mm, 1e-9) * (size - 1),
                                  (1.0 - y / max(height_mm, 1e-9)) * (size - 1)))
            if len(converted) >= 3:
                draw.polygon(converted, fill=0)
    # PIL 行 0 在顶部（y 最大），翻成行 0 = y 最小，保证所有轴索引单调递增
    return np.flipud(np.asarray(image) > 127)


def choose_alignment(front_regions, top_regions, side_regions, width, depth, height, size=64):
    """
    枚举俯视/侧视镜像翻转，返回 (volume, flips, raster) 最大的一致组合
    """
    front_mask = raster_polys(front_regions, width, height, size).astype(np.int32)  # [z, x]
    front_mask = front_mask.T  # [x, z]
    best = None
    raster_cache = {}
    for top_flip_x in (False, True):
        for top_flip_y in (False, True):
            top_mask = raster_polys(top_regions, width, depth, size, top_flip_x, top_flip_y).astype(np.int32)
            top_mask = top_mask.T  # [x, y]
            for side_flip_x in (False, True):
                for side_flip_y in (False, True):
                    side_mask = raster_polys(side_regions, depth, height, size,
                                              side_flip_x, side_flip_y).astype(np.int32)
                    side_mask = side_mask.T  # [y, z]
                    volume = float(np.einsum('xz,xy,yz->', front_mask, top_mask, side_mask))
                    key = (top_flip_x, top_flip_y, side_flip_x, side_flip_y)
                    if best is None or volume > best[0]:
                        best = (volume, key, top_mask, side_mask)
    volume, key, top_mask, side_mask = best
    cell = (width / size) * (depth / size) * (height / size)
    return {
        'volumeMm3': round(volume * cell, 3),
        'topFlipX': key[0], 'topFlipY': key[1], 'sideFlipX': key[2], 'sideFlipY': key[3],
        'frontMask': front_mask, 'topMask': top_mask, 'sideMask': side_mask,
    }


def apply_profile_flips(regions, width_mm, height_mm, flip_x, flip_y):
    result = []
    for region in regions:
        def convert(points):
            converted = []
            for point in points:
                x = float(point[0])
                y = float(point[1])
                if flip_x:
                    x = width_mm - x
                if flip_y:
                    y = height_mm - y
                converted.append((x, y))
            return converted
        result.append({'outer': convert(region['outer']),
                       'holes': [convert(hole) for hole in region['holes']],
                       'kind': region.get('kind'), 'source': region.get('source')})
    return result


def plan_multi_view_boolean(ir):
    front = best_view(ir)
    top = top_viewValue(ir)
    side, side_role = side_viewValue(ir)
    if front is None:
        return {'ok': False, 'reason': '没有主视图'}
    front_regions = [region for region in outer_regions(front) if not region.get('island')]
    if not front_regions:
        return {'ok': False, 'reason': '主视图无闭合轮廓'}
    dims = paired_dims(ir, front)
    width = dims.get('width') or view_size(front)[0]
    height = dims.get('height') or view_size(front)[1]
    depth = dims.get('depth')
    if depth is None and side is not None:
        side_w, side_h = view_size(side)
        if abs(side_h - height) <= max(1.0, height * 0.05):
            depth = side_w
    if depth is None:
        value, source = dimension_thickness(ir)
        depth = value
    if not depth or depth <= 0:
        return {'ok': False, 'reason': '无法确定深度（缺少俯视/侧视配对）'}
    views_used = [front]
    top_regions = None
    side_regions = None
    if top is not None:
        top_w, top_h = view_size(top)
        if abs(top_w - width) <= max(1.0, width * 0.05):
            top_regions = [region for region in outer_regions(top) if not region.get('island')]
            if top_regions:
                views_used.append(top)
    if side is not None:
        side_w, side_h = view_size(side)
        if abs(side_h - height) <= max(1.0, height * 0.05):
            side_regions = [region for region in outer_regions(side) if not region.get('island')]
            if side_regions:
                views_used.append(side)
    if top_regions is None and side_regions is None:
        return {'ok': False, 'reason': '只有主视图，无法做多视图求交'}
    assumptions = ['三视图轮廓沿各自法向拉伸后 BRep 求交（visual hull）：主视 %.2f×%.2f、深度 %.2f'
                   % (width, height, depth)]
    assumptions.extend(dims.get('sources') or [])
    if top_regions is not None and side_regions is not None:
        alignment = choose_alignment(front_regions, top_regions, side_regions, width, depth, height)
        assumptions.append('俯视/侧视镜像对齐枚举：俯视 flipX=%s flipY=%s、侧视 flipX=%s flipY=%s（按最大相交体积极小化不一致）'
                           % (alignment['topFlipX'], alignment['topFlipY'],
                              alignment['sideFlipX'], alignment['sideFlipY']))
    else:
        alignment = {'topFlipX': False, 'topFlipY': False, 'sideFlipX': False, 'sideFlipY': False,
                     'volumeMm3': None}
    return {
        'ok': True,
        'strategy': 'multi_view_boolean',
        'front': front,
        'top': top,
        'side': side,
        'sideRole': side_role,
        'frontRegions': front_regions,
        'topRegions': top_regions,
        'sideRegions': side_regions,
        'widthMm': round(width, 4),
        'heightMm': round(height, 4),
        'depthMm': round(depth, 4),
        'alignment': alignment,
        'viewsUsed': [view.get('id') for view in views_used],
        'assumptions': assumptions,
        'reason': '%d 个视图轮廓求交（%s），可表达台阶/缺口；深度 %.2f mm'
                  % (len(views_used), '+'.join(view.get('role') or view.get('id') for view in views_used), depth),
    }


def build_multi_view_boolean(plan):
    front, top, side = plan['front'], plan['top'], plan['side']
    width, height, depth = plan['widthMm'], plan['heightMm'], plan['depthMm']
    alignment = plan['alignment']
    shapes = []
    # 主视图：X-Z 平面，沿 Y 拉伸
    front_regions = plan['frontRegions']
    faces = []
    for region in front_regions:
        faces.append(face_from_region(region, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0),
                                       view_arcs=front.get('arcs') or [], normal3d=(0.0, -1.0, 0.0)))
    front_shape = None
    for face in faces:
        prism = prismValue(face, (0.0, depth, 0.0))
        front_shape = prism if front_shape is None else fuse(front_shape, prism)
    shapes.append(front_shape)
    if plan.get('topRegions'):
        top_regions = apply_profile_flips(plan['topRegions'], width, depth,
                                           alignment['topFlipX'], alignment['topFlipY'])
        top_shape = None
        for region in top_regions:
            face = face_from_region(region, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0),
                                     view_arcs=top.get('arcs') or [], normal3d=(0.0, 0.0, -1.0))
            prism = prismValue(face, (0.0, 0.0, height))
            top_shape = prism if top_shape is None else fuse(top_shape, prism)
        shapes.append(top_shape)
    if plan.get('sideRegions'):
        side_regions = apply_profile_flips(plan['sideRegions'], depth, height,
                                            alignment['sideFlipX'], alignment['sideFlipY'])
        side_shape = None
        for region in side_regions:
            face = face_from_region(region, (0.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0),
                                     view_arcs=side.get('arcs') or [], normal3d=(-1.0, 0.0, 0.0))
            prism = prismValue(face, (width, 0.0, 0.0))
            side_shape = prism if side_shape is None else fuse(side_shape, prism)
        shapes.append(side_shape)
    shape = common([item for item in shapes if item is not None])
    shape = unify(shape)
    warnings = []
    assumptions = list(plan['assumptions'])
    punched = []
    views = [(front, 'front')]
    if top is not None:
        views.append((top, 'top'))
    if side is not None:
        views.append((side, 'right' if abs(view_size(side)[1] - height) <= 1.0 else 'left'))
    for view, role in views:
        if view is None:
            continue
        try:
            shape, extra = punch_holes(shape, view, role, {}, assumptions, warnings)
            punched.extend(extra)
        except Exception as error:  # noqa: BLE001
            warnings.append('%s 视图打孔失败：%s' % (view.get('id'), str(error)[:160]))
    if punched:
        assumptions.append('孔按视图圆/内轮廓沿法向打穿（%d 个特征）' % len(punched))
        if any(item.get('kind') == 'counterbore' for item in punched):
            assumptions.append('同心圆按「小孔通孔 + 大孔沉孔」建：沉孔深度取 0.45×局部厚度'
                               '（图纸未标沉孔深度，属经验假设，需人工确认）')
    return shape, {'punchedHoles': punched}, warnings, assumptions


# 策略 4：hollow_profile


def plan_hollow_profile(ir):
    candidates = []
    for view in ir.get('views') or []:
        if view.get('role') in ('iso', 'table', 'title-block'):
            continue
        regions = outer_regions(view)
        if not regions:
            continue
        width, height = view_size(view)
        span = min(width, height)
        if span <= 0:
            continue
        inner = [loop for loop in view_loops(view, 'inner')
                 if loop.get('source') != 'circle'
                 and min(loop_bbox(loop['points'])[2] - loop_bbox(loop['points'])[0],
                         loop_bbox(loop['points'])[3] - loop_bbox(loop['points'])[1]) > span * 0.3]
        if inner:
            outer_area = sum(abs(ring_area(region['outer'])) for region in regions)
            inner_area = sum(abs(ring_area(loop['points'])) for loop in inner)
            if outer_area > 0 and 0.1 <= inner_area / outer_area <= 0.98:
                candidates.append((inner_area / outer_area, view, regions, inner))
    if not candidates:
        return {'ok': False, 'reason': '没有「外轮廓+大内轮廓」的等截面视图'}
    candidates.sort(key=lambda item: -item[0])
    _, view, regions, inner = candidates[0]
    front = best_view(ir)
    length = None
    assumptions = []
    if front is not None and front.get('id') != view.get('id'):
        dims = paired_dims(ir, front)
        length = dims.get('depth') or dims.get('width')
        if length:
            assumptions.append('长度 %.2f mm 取自配对视图' % length)
    if not length:
        value, source = dimension_thickness(ir)
        length = value
        if value:
            assumptions.append('长度 %.2f mm 取自%s' % (value, source))
    if not length:
        return {'ok': False, 'reason': '空心截面视图有内轮廓但缺少长度方向视图'}
    return {
        'ok': True,
        'strategy': 'hollow_profile',
        'view': view,
        'regions': regions,
        'innerLoops': inner,
        'lengthMm': round(float(length), 4),
        'assumptions': assumptions,
        'reason': '视图 %s 有外轮廓 + 大内轮廓（面积比 %.2f），按空心型材沿法向拉伸 %.2f mm'
                  % (view.get('id'), inner[0]['areaMm2'] / max(regions[0]['areaMm2'] or 1, 1e-9), length),
    }


def build_hollow_profile(plan):
    view = plan['view']
    length = plan['lengthMm']
    role = view.get('role') or 'front'
    regions = plan['regions']
    shape = None
    for region in regions:
        if role in ('front', 'back'):
            origin, u_axis, v_axis, extrude = (0, 0, 0), (1, 0, 0), (0, 0, 1), (0, length, 0)
        elif role in ('top', 'bottom'):
            origin, u_axis, v_axis, extrude = (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, length)
        else:
            origin, u_axis, v_axis, extrude = (0, 0, 0), (0, 1, 0), (0, 0, 1), (length, 0, 0)
        face = face_from_region(region, origin, u_axis, v_axis,
                                 view_arcs=view.get('arcs') or [], normal3d=(0.0, 0.0, -1.0))
        prism = prismValue(face, extrude)
        shape = prism if shape is None else fuse(shape, prism)
    if shape is None:
        raise RuntimeError('hollow_profile 没有生成实体')
    shape = unify(shape)
    return shape, {}, [], list(plan['assumptions'])


# 策略 5：revolve


def plan_revolve(ir):
    for view in ir.get('views') or []:
        if view.get('role') in ('iso', 'table', 'title-block'):
            continue
        circle = is_round_view(view)
        if circle is None:
            continue
        width, height = view_size(view)
        # 另一视图里找长度
        length = None
        source_view = None
        for other in ir.get('views') or []:
            if other.get('id') == view.get('id'):
                continue
            other_w, other_h = view_size(other)
            if abs(other_w - width) <= max(0.5, width * 0.05) and other_h > width * 0.8:
                length = other_h
                source_view = other
                break
            if abs(other_h - height) <= max(0.5, height * 0.05) and other_h < height * 1.2 and other_h > width * 0.8:
                length = other_h
                source_view = other
                break
        if not length:
            value, source = dimension_thickness(ir)
            length = value
        if not length:
            continue
        return {
            'ok': True,
            'strategy': 'revolve',
            'view': view,
            'circle': circle,
            'lengthMm': round(float(length), 4),
            'sourceView': source_view,
            'assumptions': ['回转体：%s 视图为圆（Ø%.2f），长度 %.2f mm 取自 %s'
                            % (view.get('id'), float(circle['r']) * 2, length,
                               source_view.get('id') if source_view else '尺寸/默认')],
            'reason': '圆视图 Ø%.2f + 长度 %.2f mm → 回转' % (float(circle['r']) * 2, length),
        }
    return {'ok': False, 'reason': '没有「圆 + 长度」回转体特征'}


def build_revolve(plan):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir
    view = plan['view']
    circle = plan['circle']
    radius = float(circle['r'])
    length = plan['lengthMm']
    role = view.get('role') or 'front'
    if role in ('front', 'back'):
        ax2 = gp_Ax2(pnt((float(circle['cx']), 0, float(circle['cy']))), gp_Dir(0, 1, 0))
    elif role in ('top', 'bottom'):
        ax2 = gp_Ax2(pnt((float(circle['cx']), float(circle['cy']), 0)), gp_Dir(0, 0, 1))
    else:
        ax2 = gp_Ax2(pnt((0, float(circle['cx']), float(circle['cy']))), gp_Dir(1, 0, 0))
    shape = BRepPrimAPI_MakeCylinder(ax2, radius, length).Shape()
    # 同心小圆 -> 内孔（套/管）
    warnings = []
    assumptions = list(plan['assumptions'])
    punched = []
    for other in view.get('circles') or []:
        other_r = float(other['r'])
        if other_r >= radius:
            continue
        if math.hypot(float(other['cx']) - float(circle['cx']),
                      float(other['cy']) - float(circle['cy'])) <= max(0.3, radius * 0.05):
            try:
                center = ax2.Location()
                direction = ax2.Direction()
                tool = cylinder((center.X(), center.Y(), center.Z()),
                                 (direction.X(), direction.Y(), direction.Z()), other_r, length + 1.0)
                shape = cut(shape, tool)
                punched.append({'kind': 'circle', 'diameterMm': round(other_r * 2, 3), 'through': True})
            except Exception as error:  # noqa: BLE001
                warnings.append('内孔切除失败：%s' % str(error)[:160])
    if punched:
        assumptions.append('同心小圆按同轴通孔/内孔处理（%d 个）' % len(punched))
    shape = unify(shape)
    return shape, {'punchedHoles': punched}, warnings, assumptions


# 策略注册表


STRATEGIES = [
    {'name': 'section_sweep', 'priority': 1, 'plan': plan_section_sweep, 'build': build_section_sweep,
     'when': '剖面/侧视截面为 L/U/Z 折弯截面或板厚轮廓（钣金件首选）'},
    {'name': 'multi_view_boolean', 'priority': 2, 'plan': plan_multi_view_boolean,
     'build': build_multi_view_boolean, 'when': '正/俯/侧 ≥2 个正交视图轮廓，含台阶/缺口'},
    {'name': 'hollow_profile', 'priority': 3, 'plan': plan_hollow_profile, 'build': build_hollow_profile,
     'when': '同一视图有外轮廓+大内轮廓（型材/管）'},
    {'name': 'revolve', 'priority': 4, 'plan': plan_revolve, 'build': build_revolve,
     'when': '圆视图 + 长度（轴/套/管）'},
    {'name': 'profile_extrude', 'priority': 5, 'plan': plan_profile_extrude,
     'build': build_profile_extrude, 'when': '单个主视图外轮廓+内孔（板件/垫片/法兰）'},
]


def run_strategy(strategy, ir, grid=256):
    name = strategy['name']
    try:
        plan = strategy['plan'](ir)
    except Exception as error:  # noqa: BLE001
        return {'name': name, 'ok': False, 'reason': '规划失败：%s' % str(error)[:300]}
    if not plan or not plan.get('ok'):
        return {'name': name, 'ok': False, 'reason': (plan or {}).get('reason') or '不适用'}
    try:
        shape, extras, warnings, assumptions = strategy['build'](plan)
    except Exception as error:  # noqa: BLE001
        return {'name': name, 'ok': False, 'reason': '构建失败：%s' % str(error)[:300],
                'trace': traceback.format_exc(limit=3)}
    if shape is None:
        return {'name': name, 'ok': False, 'reason': '构建结果为空'}
    shape, faces_before, faces_after = clean_shape(shape)
    if warnings is None:
        warnings = []
    warnings.append('布尔后网格清理：面数 %d → %d（UnifySameDomain + ShapeFix）'
                    % (faces_before, faces_after))
    try:
        stats = U.shape_stats(shape)
    except Exception as error:  # noqa: BLE001
        return {'name': name, 'ok': False, 'reason': '几何统计失败：%s' % str(error)[:200]}
    if not stats.get('bboxMm') or stats.get('solidCount', 0) < 1 or stats.get('volumeMm3', 0) <= 0:
        return {'name': name, 'ok': False, 'reason': '实体无效（bbox/体积/实体数异常）'}
    verification = reproject.verify_shape(shape, ir, outdir=None, grid=grid, write_overlay=False)
    bbox_checks = verify_bbox(ir, stats['bboxMm'], plan)
    score = verification.get('score') or 0.0
    penalty = 0.0
    if not bbox_checks['ok']:
        penalty += 0.15
    score = score - penalty
    return {
        'name': name, 'ok': True, 'plan': plan, 'shape': shape, 'params': extras,
        'warnings': warnings, 'assumptions': assumptions,
        'geometry': stats, 'verification': verification,
        'bboxChecks': bbox_checks, 'score': round(score, 4),
        'reason': plan.get('reason', ''),
    }


# 校验

def expected_sizes(ir):
    """
    从配对视图推断期望 bbox（X=主视宽, Y=深度, Z=主视高）
    """
    front = best_view(ir)
    if front is None:
        return None
    dims = paired_dims(ir, front)
    if not dims.get('width') or not dims.get('height') or not dims.get('depth'):
        return None
    return {'width': dims['width'], 'height': dims['height'], 'depth': dims['depth'],
            'sources': dims.get('sources') or []}


def verify_bbox(ir, bbox_mm, plan=None):
    expected = expected_sizes(ir)
    if not expected:
        return {'ok': False, 'detail': '缺少配对视图尺寸，无法核对包围盒'}
    model = {'width': bbox_mm[0], 'depth': bbox_mm[1], 'height': bbox_mm[2]}
    checks = []
    ok = True
    for key in ('width', 'depth', 'height'):
        delta = float(model[key]) - float(expected[key])
        tolerance = max(0.5, float(expected[key]) * 0.01)
        good = abs(delta) <= tolerance
        ok = ok and good
        checks.append({'axis': key, 'expectedMm': round(float(expected[key]), 3),
                       'modelMm': round(float(model[key]), 3), 'deltaMm': round(delta, 3),
                       'ok': good})
    return {'ok': ok, 'checks': checks, 'expected': {key: round(float(value), 3)
                                                     for key, value in expected.items() if key != 'sources'},
            'sources': expected['sources']}


def truth_compare(shape, truth_path):
    if not truth_path or not os.path.isfile(truth_path):
        return None
    try:
        truth_model = U.load_step_shape(truth_path)
        truth_shape = truth_model.val()
        truth_stats = U.shape_stats(truth_shape)
        model_stats = U.shape_stats(shape)
        truth_bbox = truth_stats['bboxMm']
        model_bbox = model_stats['bboxMm']
        # 方向对齐：按体积/bbox 排序比较（同时给出排序后各方向误差）
        sorted_truth = sorted(truth_bbox)
        sorted_model = sorted(model_bbox)
        abs_errors = [abs(m - t) for m, t in zip(sorted_model, sorted_truth)]
        # 最优方向置换误差
        import itertools
        best = None
        for order in itertools.permutations(range(3)):
            errors = [abs(model_bbox[order[index]] - truth_bbox[index]) for index in range(3)]
            if best is None or max(errors) < max(best[0]):
                best = (errors, order)
        return {
            'truthPath': os.path.abspath(truth_path),
            'truthStats': truth_stats,
            'modelStats': model_stats,
            'bboxErrorSortedMm': [round(value, 3) for value in abs_errors],
            'bboxErrorBestOrderMm': [round(value, 3) for value in best[0]],
            'bboxBestOrder': list(best[1]),
            'bboxMaxErrorMm': round(max(best[0]), 3),
            'volumeErrorMm3': round(model_stats['volumeMm3'] - truth_stats['volumeMm3'], 3),
            'volumeErrorRatio': round(model_stats['volumeMm3'] / truth_stats['volumeMm3'] - 1.0, 4)
            if truth_stats['volumeMm3'] else None,
            'ok': max(best[0]) <= 1.0,
        }
    except Exception as error:  # noqa: BLE001
        return {'error': str(error)[:300], 'truthPath': os.path.abspath(truth_path)}


# 结构自检（主平面/轮廓面积）

VIEW_DIRECTIONS = {
    'front': (0.0, -1.0, 0.0), 'back': (0.0, 1.0, 0.0),
    'top': (0.0, 0.0, -1.0), 'bottom': (0.0, 0.0, 1.0),
    'right': (-1.0, 0.0, 0.0), 'left': (1.0, 0.0, 0.0),
}


def face_normal_area(shape):
    """
    面 -> (面积, 法向)；只统计平面（曲面近似交给重投影）
    """
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepLProp import BRepLProp_SLProps
    from OCP.GProp import GProp_GProps
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    result = []
    explorer = TopExp_Explorer(U.occ(shape), TopAbs_FACE)
    while explorer.More():
        try:
            face = TopoDS.Face_s(explorer.Current())
            adaptor = BRepAdaptor_Surface(face)
            if adaptor.GetType() != GeomAbs_Plane:
                explorer.Next()
                continue
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(face, props)
            area = float(props.Mass())
            u0, u1 = adaptor.FirstUParameter(), adaptor.LastUParameter()
            v0, v1 = adaptor.FirstVParameter(), adaptor.LastVParameter()
            mid_u, mid_v = (u0 + u1) / 2.0, (v0 + v1) / 2.0
            surface_props = BRepLProp_SLProps(adaptor, mid_u, mid_v, 1, 1e-6)
            normal = surface_props.Normal()
            nx, ny, nz = float(normal.X()), float(normal.Y()), float(normal.Z())
            if face.Orientation() == TopAbs_REVERSED:
                nx, ny, nz = -nx, -ny, -nz
            result.append({'area': area, 'normal': (nx, ny, nz)})
        except Exception:  # noqa: BLE001
            pass
        explorer.Next()
    return result


def face_polygon2d(face, axes):
    """
    平面 face -> 2D 外环/内环点（投影到 axes 指定的两个坐标分量）
    """
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_WIRE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.BRepTools import BRepTools_WireExplorer

    def wire_points(wire):
        points = []
        explorer = BRepTools_WireExplorer(wire)
        while explorer.More():
            try:
                edge = explorer.Current()
                curve = BRepAdaptor_Curve(edge)
                first, last = curve.FirstParameter(), curve.LastParameter()
                count = 2 if curve.GetType() == 0 else 8
                for index in range(count):
                    value = curve.Value(first + (last - first) * index / float(max(count - 1, 1)))
                    coordinates = (value.X(), value.Y(), value.Z())
                    points.append((float(coordinates[axes[0]]), float(coordinates[axes[1]])))
            except Exception:  # noqa: BLE001
                pass
            explorer.Next()
        return points

    polygons = []
    try:
        outer = wire_points(face.OuterWire())
        if len(outer) >= 3:
            polygons.append(outer)
        inner_explorer = TopExp_Explorer(U.occ(face), TopAbs_WIRE)
        first = True
        while inner_explorer.More():
            wire = TopoDS.Wire_s(inner_explorer.Current())
            if not first:
                points = wire_points(wire)
                if len(points) >= 3:
                    polygons.append(points)
            first = False
            inner_explorer.Next()
    except Exception:  # noqa: BLE001
        return None
    return polygons


def silhouette_area(shape, role):
    """
    模型沿视图方向的投影轮廓面积：所有面投影到视图平面后求并（Shapely）
    """
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    view_axes = {'front': (0, 2), 'back': (0, 2), 'top': (0, 1), 'bottom': (0, 1),
                 'right': (1, 2), 'left': (1, 2)}
    axes = view_axes.get(role)
    if axes is None:
        return None
    polygons = []
    for face in planar_faces(shape):
        face_polygons = face_polygon2d(face, axes)
        if not face_polygons:
            continue
        try:
            outer = Polygon(face_polygons[0])
            if not outer.is_valid:
                outer = outer.buffer(0)
            holes = []
            for hole_points in face_polygons[1:]:
                hole = Polygon(hole_points)
                if not hole.is_valid:
                    hole = hole.buffer(0)
                if hole.area > 1e-6:
                    holes.append(hole)
            region = outer
            for hole in holes:
                region = region.difference(hole)
            if region.area > 1e-9:
                polygons.append(region)
        except Exception:  # noqa: BLE001
            continue
    if not polygons:
        return {'areaMm2': 0.0, 'planarAreaMm2': 0.0}
    union = unary_union(polygons)
    return {'areaMm2': round(float(union.area), 3),
            'planarAreaMm2': round(float(sum(item['area'] for item in face_normal_area(shape))), 3)}


def planar_faces(shape):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    result = []
    explorer = TopExp_Explorer(U.occ(shape), TopAbs_FACE)
    while explorer.More():
        try:
            face = TopoDS.Face_s(explorer.Current())
            if BRepAdaptor_Surface(face).GetType() == GeomAbs_Plane:
                result.append(face)
        except Exception:  # noqa: BLE001
            pass
        explorer.Next()
    return result


def drawing_net_area(view):
    if view.get('contourAreaMm2') is not None:
        return float(view['contourAreaMm2'])
    outer = [loop for loop in view.get('loops') or [] if loop.get('kind') == 'outer']
    inner = [loop for loop in view.get('loops') or [] if loop.get('kind') == 'inner']
    total = 0.0
    for loop in outer:
        total += abs(ring_area(normalize_ring(loop_points(loop))))
    for loop in inner:
        total -= abs(ring_area(normalize_ring(loop_points(loop))))
    return total


def verify_structure(verification, tolerance=0.05):
    """
    主平面/轮廓结构自检：图纸轮廓填充面积 vs 模型投影填充面积（来自 silhouette 掩码）。

    两者都是「视图平面上的材料覆盖面积」，口径一致；相对误差阈值 5%
    """
    views = []
    # 只核对主视图（front）：侧视图在钣金/扫掠件里常是简化轮廓，与模型投影口径不完全一致，
    # 侧视差异记录在 verification.views[*].iouSilhouette，不进入 needsReview。
    available = verification.get('views') or {}
    target_roles = ['front'] if 'front' in available else list(available)[:1]
    for role in target_roles:
        metrics = available.get(role) or {}
        if not metrics.get('ok'):
            continue
        drawing_area = metrics.get('drawingSilhouetteAreaMm2')
        model_area = metrics.get('modelSilhouetteAreaMm2')
        if not drawing_area or not model_area:
            continue
        relative = (float(model_area) - float(drawing_area)) / float(drawing_area)
        views.append({
            'role': role,
            'drawingSilhouetteAreaMm2': round(float(drawing_area), 2),
            'modelSilhouetteAreaMm2': round(float(model_area), 2),
            'relativeError': round(relative, 4),
            'silhouetteIou': metrics.get('iouSilhouette'),
            'ok': abs(relative) <= tolerance,
        })
    return {
        'views': views,
        'ok': bool(views) and all(item['ok'] for item in views),
        'note': '只核对主视图：图纸/模型均为视图平面填充轮廓面积（外轮廓−内孔），口径一致，阈值 5%；'
                '侧视图多为简化轮廓，仅记录不触发 needsReview',
    }


def verify_holes(shape, ir):
    """
    孔径核对：图纸圆直径（去同心） vs 模型圆柱孔直径
    """
    from collections import Counter
    model = U.count_cylindrical_holes(shape)
    model_diameters = sorted(model['byDiameter'].keys())
    drawing_by_view = {}
    for view in ir.get('views') or []:
        role = view.get('role')
        if role not in ('front', 'top', 'right', 'left', 'bottom', 'back'):
            continue
        diameters = []
        for circle in view.get('circles') or []:
            radius = float(circle.get('r') or 0.0)
            diameter = round(radius * 2.0, 2)
            if diameter < 0.5:
                continue
            if circle.get('role') == 'outer':
                continue
            # 同心圆只保留外层（沉孔基准），但内层作为沉孔特征另记
            diameters.append(diameter)
        if diameters:
            drawing_by_view[role] = sorted(set(diameters))
    checks = []
    for role, diameters in drawing_by_view.items():
        matched = 0
        for diameter in diameters:
            if any(abs(diameter - model_diameter) <= max(0.3, diameter * 0.06)
                   for model_diameter in model_diameters):
                matched += 1
        checks.append({'role': role, 'drawingDiametersMm': diameters,
                       'modelDiametersMm': model_diameters,
                       'matched': matched, 'total': len(diameters),
                       'ok': matched >= len(diameters) - 1})
    return {
        'modelHoleCount': model['count'],
        'modelByDiameter': model['byDiameter'],
        'views': checks,
        'ok': all(item['ok'] for item in checks) if checks else None,
    }


# 导出

def export_files(shape, outdir, name='part'):
    import cadquery as cq
    os.makedirs(outdir, exist_ok=True)
    step_path = os.path.join(outdir, name + '.step')
    stl_path = os.path.join(outdir, name + '.stl')
    png_path = os.path.join(outdir, name + '.png')
    wrapped = cq.Shape.cast(shape)
    cq.exporters.export(wrapped, step_path)
    cq.exporters.export(wrapped, stl_path, tolerance=0.05, angularTolerance=0.2)
    preview = None
    try:
        preview = render_png(stl_path, png_path)
    except Exception as error:  # noqa: BLE001
        preview = None
    return {'step': os.path.abspath(step_path), 'stl': os.path.abspath(stl_path),
            'png': os.path.abspath(preview) if preview else None}


def load_stl_triangles(path):
    with open(path, 'rb') as handle:
        header = handle.read(80)
        count = struct.unpack('<I', handle.read(4))[0]
        triangles = np.zeros((count, 3, 3), dtype=np.float32)
        for index in range(count):
            data = handle.read(50)
            if len(data) < 50:
                break
            values = struct.unpack('<12fH', data)
            triangles[index] = np.array(values[3:12], dtype=np.float32).reshape(3, 3)
    return triangles


def render_png(stl_path, png_path, size=800):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection
    triangles = load_stl_triangles(stl_path)
    if len(triangles) == 0:
        return None
    figure = plt.figure(figsize=(8, 8), dpi=100)
    axes = figure.add_subplot(111, projection='3d')
    collection = Poly3DCollection(triangles, alpha=0.95, linewidths=0.05, edgecolors=(0.2, 0.2, 0.2, 0.15))
    collection.set_facecolor((0.55, 0.7, 0.85))
    axes.add_collection3d(collection)
    all_points = triangles.reshape(-1, 3)
    mins = all_points.min(axis=0)
    maxs = all_points.max(axis=0)
    center = (mins + maxs) / 2.0
    radius = float(np.max(maxs - mins)) / 2.0 or 1.0
    axes.set_xlim(center[0] - radius, center[0] + radius)
    axes.set_ylim(center[1] - radius, center[1] + radius)
    axes.set_zlim(center[2] - radius, center[2] + radius)
    axes.set_box_aspect((1, 1, 1))
    axes.view_init(elev=24, azim=-58)
    axes.set_xlabel('X mm')
    axes.set_ylabel('Y mm')
    axes.set_zlabel('Z mm')
    axes.set_title('reconstructed solid (bbox %.1f×%.1f×%.1f mm)'
                   % tuple(float(value) for value in (maxs - mins)))
    figure.tight_layout()
    figure.savefig(png_path, dpi=100)
    plt.close(figure)
    return png_path


# 主流程


def reconstruct(ir_path, outdir, strategy_name='auto', truth_path=None, grid_select=256, grid_final=512,
                write_overlay=True):
    ir = load_ir(ir_path)
    if not (ir.get('viewPairing') or {}):
        try:
            view_roles.assign_roles(ir)
        except Exception:  # noqa: BLE001
            pass
    os.makedirs(outdir, exist_ok=True)
    candidates = []
    chosen = None
    for strategy in STRATEGIES:
        if strategy_name != 'auto' and strategy['name'] != strategy_name:
            continue
        result = run_strategy(strategy, ir, grid=grid_select)
        summary = {
            'name': result['name'], 'ok': result.get('ok'),
            'applicable': result.get('ok') or False,
            'reason': result.get('reason'),
            'score': result.get('score'),
            'geometry': result.get('geometry'),
            'iouMean': (result.get('verification') or {}).get('iouMean') if result.get('ok') else None,
            'assumptions': result.get('assumptions') if result.get('ok') else None,
            'bboxChecks': result.get('bboxChecks') if result.get('ok') else None,
        }
        candidates.append(summary)
        if result.get('ok'):
            if chosen is None or result['score'] > chosen['score'] + 0.02:
                chosen = result
            elif abs(result['score'] - chosen['score']) <= 0.02:
                chosen_priority = next(item['priority'] for item in STRATEGIES if item['name'] == chosen['name'])
                if strategy['priority'] < chosen_priority:
                    chosen = result
    if chosen is None:
        payload = {
            'schema': 'cad-recon/v1', 'irPath': os.path.abspath(ir_path),
            'strategy': strategy_name, 'ok': False,
            'error': '所有策略都不适用或失败：' + '；'.join(
                '%s(%s)' % (item['name'], item['reason']) for item in candidates),
            'candidates': candidates,
            'needsReview': True,
            'assumptions': [], 'verification': {},
        }
        path = os.path.join(outdir, 'recon.json')
        U.write_json(path, payload)
        return payload, path
    shape = chosen['shape']
    verification = reproject.verify_shape(shape, ir, outdir=outdir, grid=grid_final,
                                          write_overlay=write_overlay,
                                          label=os.path.basename(os.path.dirname(outdir)))
    structure = verify_structure(verification)
    holes = verify_holes(shape, ir)
    verification['structure'] = structure
    verification['holeCheck'] = holes
    # 主视图（轮廓线最多的正交视图）IoU 作为主指标
    available = [role for role, metrics in (verification.get('views') or {}).items() if metrics.get('ok')]
    primary_role = 'front' if 'front' in available else (available[0] if available else None)
    verification['primaryView'] = primary_role
    primary_metrics = verification['views'].get(primary_role) or {}
    verification['iouPrimary'] = round(float(primary_metrics.get('iou') or 0.0), 4)
    verification['iouSilhouettePrimary'] = round(float(primary_metrics.get('iouSilhouette') or 0.0), 4)
    verification['iouContourMean'] = round(float(np.mean([
        metrics['iou'] for metrics in (verification.get('views') or {}).values() if metrics.get('ok')
    ] or [0.0])), 4)
    files = export_files(shape, outdir)
    truth = truth_compare(shape, truth_path)
    stats = U.shape_stats(shape)
    stats['faceCount'] = face_count(shape)
    stats['edgeCount'] = edge_count(shape)
    bbox_checks = verify_bbox(ir, stats['bboxMm'], chosen.get('plan'))
    # needsReview
    review_reasons = []
    if (verification.get('iouSilhouettePrimary') or 0.0) < 0.8:
        review_reasons.append('主视图 %s 轮廓填充 IoU %.3f < 0.8（线稿 IoU %.3f）' % (
            verification.get('primaryView'), verification.get('iouSilhouettePrimary') or 0.0,
            verification.get('iouPrimary') or 0.0))
    if not structure.get('ok'):
        for item in structure.get('views') or []:
            if not item['ok']:
                review_reasons.append('结构面积偏差：%s 视图图纸 %.1f mm² vs 模型投影 %.1f mm²（%.1f%%）'
                                      % (item['role'], item.get('drawingSilhouetteAreaMm2') or 0.0,
                                         item.get('modelSilhouetteAreaMm2') or 0.0,
                                         item['relativeError'] * 100))
    if holes.get('ok') is False:
        for item in holes.get('views') or []:
            if not item['ok']:
                review_reasons.append('孔径核对不一致：%s 视图图纸 %s vs 模型 %s'
                                      % (item['role'], item['drawingDiametersMm'], item['modelDiametersMm']))
    if not bbox_checks.get('ok'):
        review_reasons.append('包围盒核对失败：' + '；'.join(
            '%s 期望 %.2f 实测 %.2f' % (check['axis'], check['expectedMm'], check['modelMm'])
            for check in bbox_checks.get('checks') or [] if not check['ok']))
    for view in ir.get('views') or []:
        if view.get('profileDegraded'):
            review_reasons.append('视图 %s 轮廓闭合降级（%s）' % (view.get('id'), view.get('source')))
    for assumption in chosen.get('assumptions') or []:
        if '默认' in assumption or '无法' in assumption or '必须人工确认' in assumption:
            review_reasons.append('假设需确认：' + assumption)
    if (verification.get('dimensionSummary') or {}).get('failed'):
        review_reasons.append('尺寸对账失败 %d 项' % len(
            verification['dimensionSummary']['failed']))
    if truth is not None and not truth.get('ok', False):
        review_reasons.append('与真值 STEP 不一致：bbox 最大误差 %.2f mm、体积误差 %+.1f%%'
                              % (truth.get('bboxMaxErrorMm') or 0.0,
                                 (truth.get('volumeErrorRatio') or 0.0) * 100.0))
    needs_review = bool(review_reasons)
    payload = {
        'schema': 'cad-recon/v1',
        'irPath': os.path.abspath(ir_path),
        'strategy': chosen['name'],
        'strategyReason': chosen.get('reason'),
        'params': {
            'thicknessMm': (chosen.get('plan') or {}).get('thicknessMm'),
            'depthMm': (chosen.get('plan') or {}).get('depthMm'),
            'lengthMm': (chosen.get('plan') or {}).get('lengthMm'),
            'punchedHoles': len((chosen.get('params') or {}).get('punchedHoles') or []),
        },
        'files': files,
        'geometry': stats,
        'verification': verification,
        'checks': [
            {'name': 'bbox_vs_views', 'ok': bbox_checks.get('ok'),
             'detail': json.dumps(bbox_checks.get('checks'), ensure_ascii=False)},
            {'name': 'solid_valid', 'ok': stats.get('solidCount', 0) >= 1,
             'detail': 'solidCount=%d' % stats.get('solidCount', 0)},
            {'name': 'reprojection_primary', 'ok': (verification.get('iouSilhouettePrimary') or 0.0) >= 0.8,
             'detail': '%s silhouette IoU=%.3f / line IoU=%.3f' % (
                 verification.get('primaryView'),
                 verification.get('iouSilhouettePrimary') or 0.0,
                 verification.get('iouPrimary') or 0.0)},
            {'name': 'structure_area', 'ok': structure.get('ok'),
             'detail': json.dumps(structure.get('views'), ensure_ascii=False)},
            {'name': 'face_count', 'ok': (stats.get('faceCount') or 0) < 100,
             'detail': 'faceCount=%s（目标 <100）' % stats.get('faceCount')},
        ],
        'bboxChecks': bbox_checks,
        'assumptions': chosen.get('assumptions') or [],
        'warnings': (chosen.get('warnings') or []) + (ir.get('warnings') or [])[:20],
        'needsReview': needs_review,
        'reviewReasons': review_reasons,
        'candidates': candidates,
        'truth': truth,
        'sourceViews': {
            'pairing': ir.get('viewPairing'),
            'roles': {view.get('id'): {'role': view.get('role'),
                                       'confidence': view.get('roleConfidence'),
                                       'sizeMm': [round(view_size(view)[0], 3), round(view_size(view)[1], 3)]}
                      for view in ir.get('views') or []},
        },
        'generator': {'tool': 'recon-core', 'version': '1.0', 'units': 'mm'},
    }
    path = os.path.join(outdir, 'recon.json')
    U.write_json(path, payload)
    return payload, path


def main(argv=None):
    parser = argparse.ArgumentParser(description='cad-ir/v1 -> 3D + 重投影校验')
    parser.add_argument('--ir', required=True)
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--strategy', default='auto')
    parser.add_argument('--truth', default=None, help='可选：真值 STEP，仅用于评估对比')
    parser.add_argument('--grid', type=int, default=512)
    parser.add_argument('--no-overlay', action='store_true')
    args = parser.parse_args(argv)
    try:
        payload, path = reconstruct(args.ir, args.outdir, strategy_name=args.strategy,
                                    truth_path=args.truth, grid_final=args.grid,
                                    write_overlay=not args.no_overlay)
        summary = {
            'ok': bool(payload.get('strategy')) and payload.get('schema') == 'cad-recon/v1',
            'recon': os.path.abspath(path),
            'strategy': payload.get('strategy'),
            'files': payload.get('files'),
            'geometry': payload.get('geometry'),
            'iouMean': (payload.get('verification') or {}).get('iouMean'),
            'score': (payload.get('verification') or {}).get('score'),
            'needsReview': payload.get('needsReview'),
            'reviewReasons': payload.get('reviewReasons'),
            'candidates': [{'name': item['name'], 'ok': item['ok'], 'score': item['score'],
                            'reason': item['reason']} for item in payload.get('candidates') or []],
            'truth': payload.get('truth'),
        }
        print('CORE_RECON_RESULT ' + json.dumps(summary, ensure_ascii=False))
        return 0 if summary['ok'] else 1
    except Exception as error:  # noqa: BLE001
        print('CORE_RECON_RESULT ' + json.dumps(
            {'ok': False, 'error': str(error)[:800], 'trace': traceback.format_exc(limit=5)},
            ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
