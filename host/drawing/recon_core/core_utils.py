"""
Recon-core 共享工具：几何、HLR 投影、栅格指标、STEP 读写。

本文件只依赖 numpy / PIL / cadquery / 几何内核（anaconda python3 已装）。
不写入产品仓库；所有函数确定性（无随机）
"""
from __future__ import annotations

import hashlib
import json
import math
import os

import numpy as np


def occ(shape):
    """
    兼容 cadquery Shape / 几何内核 TopoDS_Shape（统一取 .wrapped）
    """
    return shape.wrapped if hasattr(shape, 'wrapped') else shape


# 基础 IO


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: str):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1, sort_keys=False)
        handle.write('\n')


def clean_number(value, digits: int = 4):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if abs(number - round(number)) < 10 ** -digits:
        return int(round(number))
    return round(number, digits)


# 2D 多边形


def polygon_area(points) -> float:
    """
    带符号面积（y 向上，逆时针为正）
    """
    total = 0.0
    count = len(points)
    for index in range(count):
        x1, y1 = float(points[index][0]), float(points[index][1])
        x2, y2 = float(points[(index + 1) % count][0]), float(points[(index + 1) % count][1])
        total += x1 * y2 - x2 * y1
    return total / 2.0


def polygon_bbox(points):
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def point_in_polygon(x: float, y: float, polygon) -> bool:
    inside = False
    count = len(polygon)
    if count < 3:
        return False
    for index in range(count):
        x1, y1 = float(polygon[index][0]), float(polygon[index][1])
        x2, y2 = float(polygon[(index + 1) % count][0]), float(polygon[(index + 1) % count][1])
        if (y1 > y) != (y2 > y):
            xin = (x2 - x1) * (y - y1) / (y2 - y1 + 1e-30) + x1
            if x < xin:
                inside = not inside
    return inside


def polygon_perimeter(points) -> float:
    total = 0.0
    count = len(points)
    for index in range(count):
        a = points[index]
        b = points[(index + 1) % count]
        total += math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
    return total


def simplify_polygon(points, tolerance: float):
    """
    Ramer-Douglas-Peucker 简化；保持输入端点顺序
    """
    if tolerance <= 0 or len(points) < 4:
        return list(points)

    def rdp(seq):
        if len(seq) < 3:
            return list(seq)
        start, end = np.array(seq[0], dtype=float), np.array(seq[-1], dtype=float)
        vector = end - start
        length = np.linalg.norm(vector)
        distances = []
        for point in seq[1:-1]:
            value = np.array(point, dtype=float)
            if length < 1e-12:
                distances.append(float(np.linalg.norm(value - start)))
            else:
                distances.append(abs(float(np.cross(vector, value - start)) / length))
        best = int(np.argmax(distances)) if distances else 0
        if not distances or distances[best] <= tolerance:
            return [seq[0], seq[-1]]
        left = rdp(seq[:best + 2])
        right = rdp(seq[best + 1:])
        return left[:-1] + right

    return rdp(list(points))


def arc_points(cx, cy, radius, a0_deg, a1_deg, samples=None):
    """
    DXF 语义的圆弧采样（逆时针 a0->a1）
    """
    sweep = (float(a1_deg) - float(a0_deg)) % 360.0
    if sweep <= 1e-9:
        sweep = 360.0
    if samples is None:
        samples = max(3, int(abs(sweep) / 15.0) + 1)
    start = math.radians(float(a0_deg))
    total = math.radians(sweep)
    result = []
    for index in range(samples + 1):
        angle = start + total * index / samples
        result.append([cx + radius * math.cos(angle), cy + radius * math.sin(angle)])
    return result


def circle_points(cx, cy, radius, samples=72):
    result = []
    for index in range(samples):
        angle = 2.0 * math.pi * index / samples
        result.append([cx + radius * math.cos(angle), cy + radius * math.sin(angle)])
    return result


# 线段栅格


def rasterize_segments(segments, bounds, size=512, line_width=2):
    """
    把线段集合画到 bounds=[x0,y0,x1,y1] 的 size×size 布尔掩码（y 向上）
    """
    from PIL import Image, ImageDraw
    x0, y0, x1, y1 = [float(v) for v in bounds]
    width = max(x1 - x0, 1e-6)
    height = max(y1 - y0, 1e-6)
    image = Image.new('L', (size, size), 0)
    draw = ImageDraw.Draw(image)
    for segment in segments:
        a = segment[0] if isinstance(segment[0], (list, tuple)) else None
        if a is None:
            xa, ya, xb, yb = [float(v) for v in segment[:4]]
        else:
            xa, ya = float(segment[0][0]), float(segment[0][1])
            xb, yb = float(segment[1][0]), float(segment[1][1])
        pa = ((xa - x0) / width * (size - 1), (1.0 - (ya - y0) / height) * (size - 1))
        pb = ((xb - x0) / width * (size - 1), (1.0 - (yb - y0) / height) * (size - 1))
        draw.line([pa, pb], fill=255, width=line_width)
    return np.asarray(image) > 127


def dilate(mask, iterations=1):
    result = mask.astype(bool)
    for _ in range(max(1, int(iterations))):
        padded = np.pad(result, 1, mode='constant', constant_values=False)
        result = (
            padded[1:-1, 1:-1]
            | padded[:-2, 1:-1]
            | padded[2:, 1:-1]
            | padded[1:-1, :-2]
            | padded[1:-1, 2:]
        )
    return result


def mask_metrics(drawing_mask, model_mask):
    """
    IoU + 双向覆盖率 + 双向 chamfer（像素单位）
    """
    from scipy import ndimage
    drawing_mask = drawing_mask.astype(bool)
    model_mask = model_mask.astype(bool)
    if not drawing_mask.any() or not model_mask.any():
        return {
            'iou': 0.0, 'drawingCoverage': 0.0, 'modelCoverage': 0.0,
            'chamferDrawingToModel': None, 'chamferModelToDrawing': None,
        }
    inter = np.logical_and(drawing_mask, model_mask).sum()
    union = np.logical_or(drawing_mask, model_mask).sum()
    drawing_dilated = dilate(drawing_mask, 1)
    model_dilated = dilate(model_mask, 1)
    # 容差 1px 的 IoU：线稿对比常用口径（抗锯齿/采样误差不可避免）
    tol_drawing = dilate(drawing_mask, 1)
    tol_model = dilate(model_mask, 1)
    tolerant_inter = np.logical_and(tol_drawing, tol_model).sum()
    tolerant_union = np.logical_or(tol_drawing, tol_model).sum()
    drawing_covered = np.logical_and(drawing_mask, model_dilated).sum() / max(drawing_mask.sum(), 1)
    model_covered = np.logical_and(model_mask, drawing_dilated).sum() / max(model_mask.sum(), 1)
    distance_to_model = ndimage.distance_transform_edt(~model_mask)
    distance_to_drawing = ndimage.distance_transform_edt(~drawing_mask)
    chamfer_dm = float(distance_to_model[drawing_mask].mean())
    chamfer_md = float(distance_to_drawing[model_mask].mean())
    return {
        'iou': float(inter) / float(union) if union else 0.0,
        'iouTolerant1px': float(tolerant_inter) / float(tolerant_union) if tolerant_union else 0.0,
        'drawingCoverage': float(drawing_covered),
        'modelCoverage': float(model_covered),
        'chamferDrawingToModel': round(chamfer_dm, 3),
        'chamferModelToDrawing': round(chamfer_md, 3),
    }


def save_overlay(path, drawing_segments, model_segments, drawing_bounds, model_bounds,
                 size=768, title=None):
    """
    红=图纸线，蓝=模型投影线，绿色=重合（粗化后）
    """
    from PIL import Image, ImageDraw, ImageFont
    drawing_mask = rasterize_segments(drawing_segments, drawing_bounds, size=size, line_width=2)
    # 模型投影先归一化到图纸包围盒
    scaled = scale_segments_to_bounds(model_segments, model_bounds, drawing_bounds)
    model_mask = rasterize_segments(scaled, drawing_bounds, size=size, line_width=2)
    image = Image.new('RGB', (size, size), (255, 255, 255))
    pixels = np.asarray(image).copy()
    only_drawing = np.logical_and(drawing_mask, ~dilate(model_mask, 1))
    only_model = np.logical_and(model_mask, ~dilate(drawing_mask, 1))
    both = np.logical_and(drawing_mask, model_mask)
    pixels[only_drawing] = (220, 30, 30)
    pixels[only_model] = (30, 60, 220)
    pixels[both] = (20, 160, 60)
    image = Image.fromarray(pixels)
    draw = ImageDraw.Draw(image)
    legend = 'red=drawing  blue=model  green=both'
    draw.rectangle([4, 4, 4 + 7 * len(legend) + 8, 20], fill=(255, 255, 255))
    draw.text((8, 6), legend, fill=(0, 0, 0))
    if title:
        draw.rectangle([4, size - 22, 4 + 7 * len(title) + 8, size - 4], fill=(255, 255, 255))
        draw.text((8, size - 20), title, fill=(0, 0, 0))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    image.save(path)


def scale_segments_to_bounds(segments, source_bounds, target_bounds):
    sx0, sy0, sx1, sy1 = [float(v) for v in source_bounds]
    tx0, ty0, tx1, ty1 = [float(v) for v in target_bounds]
    sw = max(sx1 - sx0, 1e-9)
    sh = max(sy1 - sy0, 1e-9)
    scale = min((tx1 - tx0) / sw, (ty1 - ty0) / sh)
    result = []
    for segment in segments:
        if isinstance(segment[0], (list, tuple)):
            a, b = segment[0], segment[1]
        else:
            a, b = segment[:2], segment[2:4]
        ax = tx0 + (float(a[0]) - sx0) * scale
        ay = ty0 + (float(a[1]) - sy0) * scale
        bx = tx0 + (float(b[0]) - sx0) * scale
        by = ty0 + (float(b[1]) - sy0) * scale
        result.append([ax, ay, bx, by])
    return result


# HLR 投影

VIEW_SPECS = {
    'front': {'direction': (0.0, -1.0, 0.0), 'xdir': (1.0, 0.0, 0.0)},
    'back': {'direction': (0.0, 1.0, 0.0), 'xdir': (-1.0, 0.0, 0.0)},
    'top': {'direction': (0.0, 0.0, -1.0), 'xdir': (1.0, 0.0, 0.0)},
    'bottom': {'direction': (0.0, 0.0, 1.0), 'xdir': (1.0, 0.0, 0.0)},
    'right': {'direction': (-1.0, 0.0, 0.0), 'xdir': (0.0, 1.0, 0.0)},
    'left': {'direction': (1.0, 0.0, 0.0), 'xdir': (0.0, -1.0, 0.0)},
    'iso': {'direction': (-1.0, -1.0, -1.0), 'xdir': (1.0, -1.0, 0.0)},
}


def sample_edge(edge):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Line
    curve = BRepAdaptor_Curve(edge)
    first, last = curve.FirstParameter(), curve.LastParameter()
    if not (math.isfinite(first) and math.isfinite(last)) or last <= first:
        return []
    if curve.GetType() == GeomAbs_Line:
        count = 2
    else:
        count = 32
    points = []
    for index in range(count):
        t = first + (last - first) * (index / float(count - 1))
        value = curve.Value(t)
        points.append((float(value.X()), float(value.Y())))
    deduped = [points[0]]
    for point in points[1:]:
        if math.hypot(point[0] - deduped[-1][0], point[1] - deduped[-1][1]) > 1e-6:
            deduped.append(point)
    return deduped


def compound_polylines(compound):
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    result = []
    if compound is None or compound.IsNull():
        return result
    explorer = TopExp_Explorer(compound, TopAbs_EDGE)
    while explorer.More():
        try:
            edge = TopoDS.Edge_s(explorer.Current())
            points = sample_edge(edge)
            if len(points) >= 2:
                result.append(points)
        except Exception:
            pass
        explorer.Next()
    return result


def hlr_project(shape, view='front', with_hidden=False):
    """
    OCCT HLR 投影：返回 {'visible': [[(x,y),...]], 'hidden': [...]}。

    投影坐标系由 gp_Ax2(direction=投影方向, xdir=水平轴) 决定：
    x = xdir，y = direction × xdir（右手系）。重建/校验统一按该约定对齐
    """
    from OCP.HLRAlgo import HLRAlgo_Projector
    from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    spec = VIEW_SPECS[view]
    algo = HLRBRep_Algo()
    algo.Add(shape.wrapped if hasattr(shape, 'wrapped') else shape)
    projector = HLRAlgo_Projector(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*spec['direction']), gp_Dir(*spec['xdir'])))
    algo.Projector(projector)
    algo.Update()
    algo.Hide()
    hlr = HLRBRep_HLRToShape(algo)
    visible = []
    for part in (hlr.VCompound(), hlr.OutLineVCompound(), hlr.Rg1LineVCompound()):
        visible.extend(compound_polylines(part))
    hidden = []
    if with_hidden:
        seen = set()
        for polyline in visible:
            key = tuple((round(x, 2), round(y, 2)) for x, y in polyline)
            seen.add(key)
            seen.add(tuple(reversed(key)))
        for part in (hlr.HCompound(), hlr.OutLineHCompound(), hlr.Rg1LineHCompound()):
            for polyline in compound_polylines(part):
                key = tuple((round(x, 2), round(y, 2)) for x, y in polyline)
                if key in seen or tuple(reversed(key)) in seen:
                    continue
                hidden.append(polyline)
    return {'visible': visible, 'hidden': hidden}


def segments_from_polylines(polylines):
    segments = []
    for polyline in polylines:
        for a, b in zip(polyline, polyline[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-9:
                segments.append([float(a[0]), float(a[1]), float(b[0]), float(b[1])])
    return segments


def segments_bounds(segments):
    xs = []
    ys = []
    for segment in segments:
        xs.extend([float(segment[0]), float(segment[2])])
        ys.extend([float(segment[1]), float(segment[3])])
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def normalize_segments(segments, bounds=None):
    """
    平移到包围盒左下角（不缩放），用于图/模型投影对比
    """
    if bounds is None:
        bounds = segments_bounds(segments)
    if bounds is None:
        return [], None
    x0, y0 = bounds[0], bounds[1]
    shifted = [[s[0] - x0, s[1] - y0, s[2] - x0, s[3] - y0] for s in segments]
    return shifted, [0.0, 0.0, bounds[2] - bounds[0], bounds[3] - bounds[1]]


# STEP / 结果


def load_step_shape(path: str):
    import cadquery as cq
    model = cq.importers.importStep(path)
    return model


def shape_bbox(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    box = Bnd_Box()
    BRepBndLib.Add_s(occ(shape), box, False)
    if box.IsVoid():
        return None
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return [float(xmax - xmin), float(ymax - ymin), float(zmax - zmin)], [float(xmin), float(ymin), float(zmin)]


def shape_volume(shape) -> float:
    from OCP.GProp import GProp_GProps
    from OCP.BRepGProp import BRepGProp
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(occ(shape), props)
    return float(props.Mass())


def shape_stats(shape):
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    explorer = TopExp_Explorer(occ(shape), TopAbs_SOLID)
    solid_count = 0
    while explorer.More():
        solid_count += 1
        explorer.Next()
    bbox = shape_bbox(shape)
    return {
        'bboxMm': [round(v, 4) for v in bbox[0]] if bbox else None,
        'bboxMin': [round(v, 4) for v in bbox[1]] if bbox else None,
        'volumeMm3': round(shape_volume(shape), 3),
        'solidCount': solid_count,
    }


def count_cylindrical_holes(shape):
    """
    统计圆柱面 -> 孔（半径聚类 + 轴向 + 位置），用于孔数/孔径核对
    """
    from collections import defaultdict
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    faces = []
    explorer = TopExp_Explorer(occ(shape), TopAbs_FACE)
    while explorer.More():
        try:
            face = TopoDS.Face_s(explorer.Current())
            adaptor = BRepAdaptor_Surface(face)
            if adaptor.GetType() == 1:  # GeomAbs_Cylinder
                cylinder = adaptor.Cylinder()
                radius = float(cylinder.Radius())
                u0, u1 = adaptor.FirstUParameter(), adaptor.LastUParameter()
                v0, v1 = adaptor.FirstVParameter(), adaptor.LastVParameter()
                mid = adaptor.Value((u0 + u1) * 0.5, (v0 + v1) * 0.5)
                axis = cylinder.Axis().Direction()
                faces.append({
                    'radius': round(radius, 4),
                    'point': [round(mid.X(), 3), round(mid.Y(), 3), round(mid.Z(), 3)],
                    'axis': [round(axis.X(), 3), round(axis.Y(), 3), round(axis.Z(), 3)],
                    'area': round(float(face_area(face)), 3),
                })
        except Exception:
            pass
        explorer.Next()
    # 同轴同半径且相距 <= 2r 的两半柱面合并为一个孔
    groups = []
    for face in faces:
        for group in groups:
            ref = group[0]
            if abs(ref['radius'] - face['radius']) < 1e-3 and same_axis(ref, face):
                distance = math.dist(ref['point'], face['point'])
                if distance <= face['radius'] * 2.2 + 0.5:
                    group.append(face)
                    break
        else:
            groups.append([face])
    holes = []
    for group in groups:
        xs = [f['point'][0] for f in group]
        ys = [f['point'][1] for f in group]
        zs = [f['point'][2] for f in group]
        holes.append({
            'diameterMm': round(2.0 * group[0]['radius'], 3),
            'center': [round(float(np.mean(xs)), 3), round(float(np.mean(ys)), 3), round(float(np.mean(zs)), 3)],
            'axis': group[0]['axis'],
            'faces': len(group),
        })
    holes.sort(key=lambda item: (item['diameterMm'], item['center']))
    by_diameter = defaultdict(int)
    for hole in holes:
        by_diameter[hole['diameterMm']] += 1
    return {'count': len(holes), 'byDiameter': dict(sorted(by_diameter.items())), 'holes': holes}


def same_axis(a, b):
    dot = sum(a['axis'][index] * b['axis'][index] for index in range(3))
    return abs(abs(dot) - 1.0) < 1e-3 or abs(dot) > 0.999


def face_area(face):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(occ(face), props)
    return props.Mass()
