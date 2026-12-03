"""
重建校验：几何内核 HLR 三视图重投影 vs 图纸线框（IoU/覆盖率）+ 尺寸/孔数/体积自检。

比对流程：
1. 图纸视图线框（views.json 的 segments/arcs/circles）与实体 HLR 投影线框各自光栅化；
2. 对齐：按包围盒左下角平移（比例 1:1），并对投影轴做 4 种镜像组合搜索，取最优；
3. 指标：
- 线框覆盖率 drawingCoverage / modelCoverage / lineIoU（1px 容差膨胀）；
- 轮廓 IoU：外轮廓填充 - 内部封闭环 -> 填充区域 IoU（silhouetteIoU）；
4. 输出 overlay PNG（红=图纸，绿=模型）。

投影轴约定（image x/y 由 gp_Ax2(direction, xdir) 决定，y = direction × xdir）：
front: direction=(0,0,1),  xdir=(1,0,0)  -> image=(X, Y)
top:   direction=(0,-1,0), xdir=(1,0,0)  -> image=(X, Z)
left:  direction=(-1,0,0), xdir=(0,0,1)  -> image=(Z, Y)
"""
from __future__ import annotations

import json
import math
import os

import cv2
import numpy as np

import geom2d

VIEW_SPECS = {
    'front': {'direction': (0.0, 0.0, 1.0), 'xdir': (1.0, 0.0, 0.0)},
    'top': {'direction': (0.0, -1.0, 0.0), 'xdir': (1.0, 0.0, 0.0)},
    'left': {'direction': (-1.0, 0.0, 0.0), 'xdir': (0.0, 0.0, 1.0)},
}


# HLR

def sample_edge(edge):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Line
    curve = BRepAdaptor_Curve(edge)
    first, last = curve.FirstParameter(), curve.LastParameter()
    if not (math.isfinite(first) and math.isfinite(last)) or last <= first:
        return []
    count = 2 if curve.GetType() == GeomAbs_Line else 32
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
        except Exception:  # noqa: BLE001
            pass
        explorer.Next()
    return result


def hlr_project(shape, view='front'):
    from OCP.HLRAlgo import HLRAlgo_Projector
    from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    spec = VIEW_SPECS[view]
    algo = HLRBRep_Algo()
    algo.Add(shape)
    projector = HLRAlgo_Projector(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*spec['direction']), gp_Dir(*spec['xdir'])))
    algo.Projector(projector)
    algo.Update()
    algo.Hide()
    hlr = HLRBRep_HLRToShape(algo)
    visible = []
    for part in (hlr.VCompound(), hlr.OutLineVCompound(), hlr.Rg1LineVCompound()):
        visible.extend(compound_polylines(part))
    hidden = []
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


def polylines_to_segments(polylines):
    segments = []
    for polyline in polylines:
        for a, b in zip(polyline, polyline[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-9:
                segments.append([float(a[0]), float(a[1]), float(b[0]), float(b[1])])
    return segments


# 图纸线框

def drawing_segments(view):
    segments = [list(map(float, segment[:4])) for segment in view.get('segments') or []]
    for arc in view.get('arcs') or []:
        points = geom2d.sample_arc(arc['cx'], arc['cy'], arc['r'], arc['a0'], arc['a1'], chord=0.1)
        for a, b in zip(points, points[1:]):
            segments.append([float(a[0]), float(a[1]), float(b[0]), float(b[1])])
    for circle in view.get('circles') or []:
        points = geom2d.sample_circle(circle['cx'], circle['cy'], circle['r'], chord=0.1)
        for a, b in zip(points, points[1:]):
            segments.append([float(a[0]), float(a[1]), float(b[0]), float(b[1])])
    return segments


def segments_bounds(segments):
    xs, ys = [], []
    for segment in segments:
        xs.extend([segment[0], segment[2]])
        ys.extend([segment[1], segment[3]])
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def rasterize(segments, bounds, px_per_mm, line_px=1, margin_mm=1.0):
    x0, y0, x1, y1 = bounds
    width = max(8, int(math.ceil((x1 - x0 + 2 * margin_mm) * px_per_mm)))
    height = max(8, int(math.ceil((y1 - y0 + 2 * margin_mm) * px_per_mm)))
    mask = np.zeros((height, width), dtype=np.uint8)
    origin = (x0 - margin_mm, y0 - margin_mm)
    for segment in segments:
        ax = int(round((segment[0] - origin[0]) * px_per_mm))
        ay = int(round((segment[1] - origin[1]) * px_per_mm))
        bx = int(round((segment[2] - origin[0]) * px_per_mm))
        by = int(round((segment[3] - origin[1]) * px_per_mm))
        cv2.line(mask, (ax, ay), (bx, by), 255, line_px, cv2.LINE_8)
    return mask, origin


def silhouetteValue(mask, px_per_mm):
    """
    线框 mask -> 轮廓填充 mask（外轮廓填充 - 内部独立封闭环）。

    外轮廓 = 最大连通线框分量的最外轮廓；其余独立分量（孔/开口闭合环）按面积扣除
    """
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not contours:
        return np.zeros_like(mask)
    areas = [cv2.contourArea(item) for item in contours]
    order = int(np.argmax(areas))
    silhouette = np.zeros_like(mask)
    cv2.drawContours(silhouette, contours, order, 255, -1)
    min_area_px = 1.0 * px_per_mm * px_per_mm
    for index, contour in enumerate(contours):
        if index == order:
            continue
        if cv2.contourArea(contour) < min_area_px:
            continue
        cv2.drawContours(silhouette, [contour], 0, 0, -1)
    return silhouette


def flip_segments(segments, bounds, flip_x, flip_y):
    if not flip_x and not flip_y:
        return [list(segment) for segment in segments]
    x0, y0, x1, y1 = bounds
    result = []
    for ax, ay, bx, by in segments:
        if flip_x:
            ax, bx = x0 + x1 - ax, x0 + x1 - bx
        if flip_y:
            ay, by = y0 + y1 - ay, y0 + y1 - by
        result.append([ax, ay, bx, by])
    return result


def dilateValue(mask, iterations=1):
    return cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=iterations)


# 单视图比对

def compare_view(model_segments, view, name, ppm=None):
    """
    返回对比指标 + 选中的对齐/镜像组合
    """
    drawing = drawing_segments(view)
    if not drawing:
        raise RuntimeError('图纸视图 %s 没有线框几何' % name)
    if not model_segments:
        raise RuntimeError('模型 %s 投影为空' % name)
    draw_bounds = segments_bounds(drawing)
    model_bounds = segments_bounds(model_segments)
    span = max(draw_bounds[2] - draw_bounds[0], draw_bounds[3] - draw_bounds[1],
               model_bounds[2] - model_bounds[0], model_bounds[3] - model_bounds[1], 1e-6)
    if ppm is None:
        ppm = max(3.0, min(16.0, 2600.0 / span))
    best = None
    for flip_x in (False, True):
        for flip_y in (False, True):
            flipped = flip_segments(drawing, draw_bounds, flip_x, flip_y)
            flipped_bounds = segments_bounds(flipped)
            # 平移到模型包围盒左下角
            dx = model_bounds[0] - flipped_bounds[0]
            dy = model_bounds[1] - flipped_bounds[1]
            moved = [[s[0] + dx, s[1] + dy, s[2] + dx, s[3] + dy] for s in flipped]
            bounds = [min(model_bounds[0], flipped_bounds[0] + dx), min(model_bounds[1], flipped_bounds[1] + dy),
                      max(model_bounds[2], flipped_bounds[2] + dx), max(model_bounds[3], flipped_bounds[3] + dy)]
            drawing_mask, origin = rasterize(moved, bounds, ppm)
            model_mask, _ = rasterize(model_segments, bounds, ppm)
            # 指标
            drawing_d = dilateValue(drawing_mask)
            model_d = dilateValue(model_mask)
            drawing_fraction = np.count_nonzero(drawing_mask) or 1
            model_fraction = np.count_nonzero(model_mask) or 1
            drawing_coverage = np.count_nonzero(drawing_mask & model_d) / float(drawing_fraction)
            model_coverage = np.count_nonzero(model_mask & drawing_d) / float(model_fraction)
            inter = np.count_nonzero(drawing_mask & model_mask)
            union = np.count_nonzero(drawing_mask | model_mask) or 1
            line_iou = inter / float(union)
            line_f1 = 0.0
            if drawing_coverage + model_coverage > 0:
                line_f1 = 2 * drawing_coverage * model_coverage / (drawing_coverage + model_coverage)
            silhouette_drawing = silhouetteValue(drawing_mask, ppm)
            silhouette_model = silhouetteValue(model_mask, ppm)
            s_inter = np.count_nonzero(silhouette_drawing & silhouette_model)
            s_union = np.count_nonzero(silhouette_drawing | silhouette_model) or 1
            silhouette_iou = s_inter / float(s_union)
            score = 0.5 * line_f1 + 0.5 * silhouette_iou
            candidate = {
                'flipX': flip_x, 'flipY': flip_y, 'score': round(score, 4),
                'drawingCoverage': round(drawing_coverage, 4),
                'modelCoverage': round(model_coverage, 4),
                'lineIoU': round(line_iou, 4), 'lineF1': round(line_f1, 4),
                'silhouetteIoU': round(silhouette_iou, 4),
                'pxPerMm': round(ppm, 3),
                '_drawingMask': drawing_mask, '_modelMask': model_mask,
                '_silhouetteDrawing': silhouette_drawing, '_silhouetteModel': silhouette_model,
                '_origin': origin, '_bounds': bounds,
            }
            if best is None or candidate['score'] > best['score']:
                best = candidate
    return best


def save_overlay(path, result, view, name, extra_lines=None):
    """
    红=图纸线框，绿=模型线框，蓝=模型轮廓；可选叠加额外文字行
    """
    drawing_mask = result['_drawingMask']
    model_mask = result['_modelMask']
    height, width = drawing_mask.shape
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    canvas[drawing_mask > 0] = (60, 60, 220)
    overlay = canvas.copy()
    overlay[model_mask > 0] = (40, 180, 40)
    canvas = overlay
    # 轮廓差异淡色显示
    diff = (result['_silhouetteDrawing'] > 0) & (result['_silhouetteModel'] == 0)
    canvas[diff] = (150, 150, 255)
    upscale = 1
    if max(width, height) < 900:
        upscale = max(1, int(900 / max(width, height)))
        canvas = cv2.resize(canvas, (width * upscale, height * upscale), interpolation=cv2.INTER_NEAREST)
    lines = ['%s  lineF1=%.3f  silIoU=%.3f  drawCov=%.3f  modelCov=%.3f  flip=(%s,%s)'
             % (name, result['lineF1'], result['silhouetteIoU'], result['drawingCoverage'],
                result['modelCoverage'], result['flipX'], result['flipY'])]
    lines.extend(extra_lines or [])
    for index, text in enumerate(lines):
        cv2.putText(canvas, text, (6, 16 + 16 * index), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 0), 1, cv2.LINE_AA)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    cv2.imwrite(path, canvas)
    return path


def save_wireframe_png(path, segments, ppm=3.0):
    bounds = segments_bounds(segments)
    if not bounds:
        return None
    mask, _ = rasterize(segments, bounds, ppm, line_px=1, margin_mm=2.0)
    image = 255 - mask
    if image.shape[0] < 500:
        scale = max(1, int(700 / image.shape[0]))
        image = cv2.resize(image, (image.shape[1] * scale, image.shape[0] * scale),
                           interpolation=cv2.INTER_NEAREST)
    cv2.imwrite(path, image)
    return path
