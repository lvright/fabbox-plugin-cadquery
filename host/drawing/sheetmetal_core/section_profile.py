"""
截面视图 -> 薄壁截面参数 + 可拉伸截面多边形（C/L/U/Z）。

输入是 dxf_views.py 产出的视图（含封闭区域 innerLoops/outerLoop 与原始线段/圆弧），
输出：
- profile2d.points：零件坐标下的闭合截面多边形（u->Z 深度, v->Y 高度）；
- shape：C / L / U / Z / I 分类；
- webMm / flangeMm / thicknessMm / bendRadiusMm / openDirectionMm 等参数。

截面视图判定：优先 role=left，其次 role=right（左右视图镜像，几何等价）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import geom2d  # noqa: E402


def emit(payload):
    print('SHEETMETAL_PROFILE ' + json.dumps(payload, ensure_ascii=False))


# 视图选择

def pick_section_view(views, front=None):
    """
    挑截面视图：left > right > 未知但高度与主视图一致的最小宽度视图
    """
    by_role = {}
    for view in views:
        by_role.setdefault(view.get('role'), []).append(view)
    for role in ('left', 'right', 'section'):
        if by_role.get(role):
            candidates = by_role[role]
            # 有多张时取面积最小的（截面通常最窄）
            return min(candidates, key=lambda view: view['bboxMm'][0] * view['bboxMm'][1]), role
    # 兜底：与主视图高度一致、宽度最小
    if front is not None:
        height = front['bboxMm'][1]
        candidates = [view for view in views
                      if view.get('role') not in ('front', 'iso')
                      and abs(view['bboxMm'][1] - height) <= 1.5]
        if candidates:
            return min(candidates, key=lambda view: view['bboxMm'][0]), 'fallback-height'
    candidates = [view for view in views if view.get('role') not in ('front', 'iso')]
    if not candidates:
        raise RuntimeError('找不到截面视图（没有 left/right/非主视图的窄视图）')
    return min(candidates, key=lambda view: view['bboxMm'][0] * view['bboxMm'][1]), 'fallback-min-area'


# 截面参数

def material_intervals(polygon, fixed, axis='x', samples=401, lo=None, hi=None):
    """
    沿一条扫描线求材料区间。

    axis='x'：固定 y=fixed，沿 x 扫描，返回 [(x0,x1), ...]；
    axis='y'：固定 x=fixed，沿 y 扫描
    """
    if lo is None or hi is None:
        box = geom2d.polygon_bbox(polygon)
        lo, hi = (box[0], box[2]) if axis == 'x' else (box[1], box[3])
    intervals = []
    step = (hi - lo) / float(samples)
    inside_prev = False
    start = None
    for index in range(samples + 1):
        value = lo + step * index
        x, y = (value, fixed) if axis == 'x' else (fixed, value)
        inside = geom2d.point_in_polygon(x, y, polygon)
        if inside and not inside_prev:
            start = value
        elif not inside and inside_prev:
            intervals.append((start, value))
        inside_prev = inside
    if inside_prev:
        intervals.append((start, hi))
    return intervals


def measure_thickness(polygon, bbox):
    """
    用「平行边最短距离」测壁厚，扫描线法交叉校验
    """
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    limit = 0.35 * min(width, height)
    n = len(polygon)
    candidates = []
    for i in range(n):
        a0, a1 = polygon[i], polygon[(i + 1) % n]
        ax, ay = a1[0] - a0[0], a1[1] - a0[1]
        alen = math.hypot(ax, ay)
        if alen < 1e-9 or alen > 0.6 * max(width, height):
            continue
        angle = math.degrees(math.atan2(ay, ax)) % 180.0
        best = None
        for j in range(n):
            if abs(i - j) <= 1 or abs(i - j) >= n - 1:
                continue
            b0, b1 = polygon[j], polygon[(j + 1) % n]
            bx, by = b1[0] - b0[0], b1[1] - b0[1]
            blen = math.hypot(bx, by)
            if blen < 1e-9:
                continue
            angle_j = math.degrees(math.atan2(by, bx)) % 180.0
            if min(abs(angle - angle_j), 180.0 - abs(angle - angle_j)) > 5.0:
                continue
            # 平行：计算两线段间最近距离（取 b 两端点到 a 所在直线距离的均值，仅当投影重叠）
            ux, uy = ax / alen, ay / alen
            nx, ny = -uy, ux
            d0 = (b0[0] - a0[0]) * nx + (b0[1] - a0[1]) * ny
            d1 = (b1[0] - a0[0]) * nx + (b1[1] - a0[1]) * ny
            if d0 * d1 < 0:
                continue  # 分居两侧
            distance = min(abs(d0), abs(d1))
            if distance < 1e-6 or distance > limit:
                continue
            # 投影重叠检查
            t0 = (b0[0] - a0[0]) * ux + (b0[1] - a0[1]) * uy
            t1 = (b1[0] - a0[0]) * ux + (b1[1] - a0[1]) * uy
            overlap = min(max(t0, t1), alen) - max(min(t0, t1), 0.0)
            if overlap < 0.2 * min(alen, blen):
                continue
            if best is None or distance < best:
                best = distance
        if best is not None:
            candidates.append(best)
    candidates.sort()
    parallel_thickness = candidates[len(candidates) // 2] if candidates else None
    # 扫描线法：中高处沿 x 扫描 -> 腹板厚；中深处沿 y 扫描 -> 翼缘厚
    scan_values = []
    intervals = material_intervals(polygon, bbox[1] + height / 2.0, axis='x')
    scan_values.extend(b - a for a, b in intervals)
    intervals = material_intervals(polygon, bbox[0] + width / 2.0, axis='y')
    scan_values.extend(b - a for a, b in intervals)
    scan_values = [value for value in scan_values if 1e-6 < value <= limit]
    scan_values.sort()
    scan_thickness = scan_values[len(scan_values) // 2] if scan_values else None
    thickness = scan_thickness if scan_thickness else parallel_thickness
    return thickness, parallel_thickness, scan_thickness


def classify_section(polygon, bbox, thickness):
    """
    按腹板/翼缘的伸出方向分类 C/L/U/Z
    """
    x0 = bbox[0]
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    t = thickness or 0.0
    mid_x_intervals = material_intervals(polygon, bbox[1] + height / 2.0, axis='x')
    web_interval = max(mid_x_intervals, key=lambda item: item[1] - item[0]) if mid_x_intervals else None
    if web_interval is None:
        return {'shape': 'unknown', 'reason': '中高处没有材料区间'}
    web_lo, web_hi = web_interval
    web_side = 'left' if web_lo <= x0 + 0.5 * t + 1e-6 else ('right' if web_hi >= bbox[2] - 0.5 * t - 1e-6 else 'middle')
    # 上下翼缘：分别取翼缘厚度中线扫描
    probe = max(t * 0.5, 0.2)
    bottom_intervals = material_intervals(polygon, bbox[1] + probe, axis='x')
    top_intervals = material_intervals(polygon, bbox[3] - probe, axis='x')
    bottom = max(bottom_intervals, key=lambda item: item[1] - item[0]) if bottom_intervals else None
    top = max(top_intervals, key=lambda item: item[1] - item[0]) if top_intervals else None

    def direction(interval, web):
        if interval is None or web is None:
            return 0, 0.0
        if interval[1] > web[1] + 0.5 * t + 1e-6:
            return 1, interval[1] - web[1]
        if interval[0] < web[0] - 0.5 * t - 1e-6:
            return -1, web[0] - interval[0]
        return 0, 0.0

    bottom_dir, bottom_length = direction(bottom, web_interval)
    top_dir, top_length = direction(top, web_interval)
    if bottom_dir != 0 and top_dir != 0:
        if bottom_dir == top_dir:
            shape = 'C' if abs(bottom_length - top_length) <= max(0.1 * max(bottom_length, top_length), 0.5) else 'C'
            family = 'C/U（两翼缘同向，拓扑等价）'
        else:
            shape = 'Z'
            family = 'Z（两翼缘反向）'
    elif bottom_dir != 0 or top_dir != 0:
        shape = 'L'
        family = 'L（单折边）'
    else:
        shape = 'I'
        family = 'I（平板/无翼缘）'
    open_direction = bottom_dir if bottom_dir != 0 else top_dir
    return {
        'shape': shape,
        'shapeFamily': family,
        'webSide': web_side,
        'webIntervalMm': [round(web_lo - x0, 4), round(web_hi - x0, 4)],
        'flangeDirections': {'bottom': bottom_dir, 'top': top_dir},
        'flangeFromWebOuterMm': {
            'bottom': round(bottom_length, 4) if bottom_dir != 0 else 0.0,
            'top': round(top_length, 4) if top_dir != 0 else 0.0,
        },
        'openDirection': open_direction,
        'openDirectionText': {1: '+深度方向（+x -> +Z）', -1: '-深度方向（-x -> -Z）', 0: '无开口'}[open_direction],
    }


def detect_bend_arcs(view, polygon, tolerance=0.25):
    """
    找落在截面外轮廓上的圆弧（折弯圆角），返回半径列表
    """
    boundary = polygon
    arcs = []
    for arc in view.get('arcs') or []:
        cx, cy, radius = arc['cx'], arc['cy'], arc['r']
        a0, a1 = math.radians(arc['a0']), math.radians(arc['a1'])
        sweep = (a1 - a0) % (2 * math.pi) or 2 * math.pi
        endpoints = [(cx + radius * math.cos(a0), cy + radius * math.sin(a0)),
                     (cx + radius * math.cos(a0 + sweep), cy + radius * math.sin(a0 + sweep))]
        on_boundary = 0
        for point in endpoints:
            for (px0, py0), (px1, py1) in zip(boundary, list(boundary[1:]) + [boundary[0]]):
                dx, dy = px1 - px0, py1 - py0
                length2 = dx * dx + dy * dy
                if length2 < 1e-18:
                    continue
                t = ((point[0] - px0) * dx + (point[1] - py0) * dy) / length2
                t = max(0.0, min(1.0, t))
                if math.hypot(point[0] - (px0 + t * dx), point[1] - (py0 + t * dy)) <= tolerance:
                    on_boundary += 1
                    break
        if on_boundary == 2:
            arcs.append({'cx': round(cx, 4), 'cy': round(cy, 4), 'r': round(radius, 4),
                         'a0': arc['a0'], 'a1': arc['a1']})
    arcs.sort(key=lambda item: item['r'], reverse=True)
    return arcs


def normalize_profile(points):
    """
    平移到 bbox 左下角、吸附轴对齐、去重、记录精确尺寸
    """
    box = geom2d.polygon_bbox(points)
    shifted = [[p[0] - box[0], p[1] - box[1]] for p in points]
    shifted = geom2d.snap_axis(shifted, tolerance=0.08)
    shifted = geom2d.simplify_closed(shifted, tolerance=0.05)
    result = []
    for point in shifted:
        x, y = round(point[0], 3), round(point[1], 3)
        if result and abs(result[-1][0] - x) < 1e-9 and abs(result[-1][1] - y) < 1e-9:
            continue
        result.append([x, y])
    if len(result) >= 2 and abs(result[0][0] - result[-1][0]) < 1e-9 and abs(result[0][1] - result[-1][1]) < 1e-9:
        result.pop()
    if geom2d.polygon_area(result) < 0:
        result = list(reversed(result))
    return result


def extract_profile(views, title_material=None, thickness_fallback=None, verbose=True):
    """
    view 列表 -> 截面参数
    """
    front = next((view for view in views if view.get('role') == 'front'), None)
    section, section_role = pick_section_view(views, front)
    warnings = []
    assumptions = []
    outer = section.get('outerLoop') or []
    if not outer or not outer[0].get('points'):
        raise RuntimeError('截面视图 %s 没有提取到封闭外轮廓（轮廓可能不闭合）' % section.get('id'))
    raw_points = outer[0]['points']
    if len(raw_points) < 3:
        raise RuntimeError('截面视图 %s 外轮廓点过少（%d）' % (section.get('id'), len(raw_points)))
    profile = normalize_profile(raw_points)
    if len(profile) < 3 or abs(geom2d.polygon_area(profile)) < 1e-6:
        raise RuntimeError('截面视图 %s 外轮廓闭合失败' % section.get('id'))
    bbox = geom2d.polygon_bbox(profile)
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    area = abs(geom2d.polygon_area(profile))
    thickness, parallel_thickness, scan_thickness = measure_thickness(profile, bbox)
    classification = classify_section(profile, bbox, thickness)
    bend_arcs = detect_bend_arcs(section, profile)
    bend_outer = max((arc['r'] for arc in bend_arcs), default=None)
    bend_inner = (bend_outer - thickness) if (bend_outer is not None and thickness) else None

    # 薄壁判定：截面多边形本身是否已经是「材料截面」
    thin_limit = 0.2 * min(width, height)
    is_thin_section = bool(thickness and thickness <= thin_limit)
    if not is_thin_section:
        if thickness_fallback:
            assumptions.append('截面视图测得壁厚 %.3fmm 超过薄壁阈值 %.3fmm，改用标题栏 T=%.2fmm 做向内偏置薄壁壳'
                               % (thickness or -1, thin_limit, thickness_fallback))
            is_thin_section = True
            thickness = thickness_fallback
        else:
            warnings.append('截面不是薄壁截面（测得厚 %.3fmm，阈值 %.3fmm），且没有标题栏厚度可回退'
                            % (thickness or -1, thin_limit))
    if thickness is None:
        raise RuntimeError('无法测定截面壁厚（既没有平行边，也没有扫描线交点）')

    # 零件坐标映射：轮廓平面 = YZ（u -> Z 深度，v -> Y 高度）
    profile_part = [[round(point[0], 4), round(point[1], 4)] for point in profile]
    open_axis = classification.get('openDirection')
    open_part = {1: '+Z', -1: '-Z', 0: None}[open_axis]
    flanges = classification['flangeFromWebOuterMm']
    result = {
        'ok': True,
        'sourceViewId': section.get('id'),
        'sourceRole': section_role,
        'viewBboxMm': [round(width, 4), round(height, 4)],
        'shape': classification['shape'],
        'shapeFamily': classification['shapeFamily'],
        'webSide': classification['webSide'],
        'webMm': round(height, 4),
        'webThicknessMm': round(classification['webIntervalMm'][1] - classification['webIntervalMm'][0], 4),
        'flangeMm': {'bottom': flanges['bottom'], 'top': flanges['top']},
        'flangeFromWebInnerMm': {key: round(max(value - thickness, 0.0), 4) for key, value in flanges.items()},
        'thicknessMm': round(thickness, 4),
        'thicknessMeasurements': {'parallelEdgeMm': round(parallel_thickness, 4) if parallel_thickness else None,
                                  'scanlineMm': round(scan_thickness, 4) if scan_thickness else None},
        'isThinWalled': bool(is_thin_section),
        'bendRadiusOuterMm': round(bend_outer, 4) if bend_outer is not None else None,
        'bendRadiusInnerMm': round(bend_inner, 4) if bend_inner is not None else None,
        'bendArcs': bend_arcs,
        'openDirection': open_part,
        'profilePlane': 'YZ',
        'mapping': {'u': 'Z（深度）', 'v': 'Y（高度）', 'extrudeAxis': 'X（长度，主视图 u）'},
        'profile2d': {'points': profile_part, 'areaMm2': round(area, 4),
                      'bboxMm': [round(width, 4), round(height, 4)]},
        'assumptions': assumptions,
        'warnings': warnings,
    }
    if title_material:
        result['titleMaterial'] = title_material
    if verbose:
        print('[profile] %s(%s) %.2f x %.2f mm  shape=%s t=%.3f web=%.2f flange=%s bendR_outer=%s'
              % (section.get('id'), section_role, width, height, result['shape'], result['thicknessMm'],
                 result['webMm'], result['flangeMm'], result['bendRadiusOuterMm']))
    return result


# CLI

def load_views(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def title_thickness(views_payload):
    texts = ' '.join(item.get('text', '') for item in views_payload.get('annotations', {}).get('texts', []))
    import re
    match = re.search(r'T\s*=?\s*([0-9]+(?:\.[0-9]+)?)', texts)
    if match:
        return float(match.group(1))
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description='截面视图 -> C/L/U/Z 截面参数')
    parser.add_argument('--views', required=True, help='dxf_views.py 产出的 views.json')
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--thickness', type=float, default=None, help='标题栏厚度回退值')
    args = parser.parse_args(argv)
    try:
        payload = load_views(args.views)
        fallback = args.thickness if args.thickness is not None else title_thickness(payload)
        profile = extract_profile(payload.get('views') or [], thickness_fallback=fallback)
    except Exception as error:  # noqa: BLE001
        emit({'ok': False, 'error': str(error)})
        return 1
    os.makedirs(args.outdir, exist_ok=True)
    with open(os.path.join(args.outdir, 'profile.json'), 'w', encoding='utf-8') as handle:
        json.dump(profile, handle, ensure_ascii=False, indent=1)
    emit({'ok': True, 'profileJson': os.path.join(os.path.abspath(args.outdir), 'profile.json'),
          'shape': profile['shape'], 'thicknessMm': profile['thicknessMm'],
          'webMm': profile['webMm'], 'flangeMm': profile['flangeMm'],
          'openDirection': profile['openDirection'],
          'bendRadiusOuterMm': profile['bendRadiusOuterMm'],
          'viewBboxMm': profile['viewBboxMm'],
          'warnings': profile['warnings'] + profile['assumptions']})
    return 0


if __name__ == '__main__':
    sys.exit(main())
