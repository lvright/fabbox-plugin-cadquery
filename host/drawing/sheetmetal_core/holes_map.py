"""
孔/开口映射：视图里的内环 + 圆 -> 零件坐标下的切除特征。

坐标约定（与 section_profile 一致）：
零件坐标 X = 长度（主视图 u），Y = 高度（主视图 v），Z = 深度（截面视图 u，主视图法向）。
- 主视图（front, 308.7x37.7）：u -> X，v -> Y（孔/开口沿 Z 贯穿，切腹板）；
- 上视图（top，主视图上方，308.7x11）：u -> X，v -> Z 反向（Z = viewHeight - v），切上翼缘；
- 下视图（bottom，主视图下方，308.7x11）：u -> X，v -> Z 正向（Z = v），切下翼缘。
（上下视图的 v 与 Z 的方向约定来自左右视图/R7 孔的深度一致性交叉验证，
见 profile.json 与 report 的 assumptions；交换会让上下翼缘孔深度镜像 ~1mm。）

同心圆（沉孔/翻边孔）：外圆 = 可见侧沉孔，内圆 = 贯穿孔；
两种解释都记录在 assumptions，主模型用「阶梯孔」（外圆沉孔 0.5t + 内圆贯穿），
因为它与图纸上同时画出两个可见圆一致
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import geom2d  # noqa: E402

COUNTERBORE_DEPTH_RATIO = 0.5  # 沉孔深度 = 0.5 * 板厚


def emit(payload):
    print('SHEETMETAL_HOLES ' + json.dumps(payload, ensure_ascii=False))


def view_by_role(views, role):
    for view in views:
        if view.get('role') == role:
            return view
    return None


def dedupe_concentric(circles, tolerance=0.25):
    """
    同一圆心的同心圆分组：返回 [{'cx','cy','outerR','innerR',...}]
    """
    groups = []
    for circle in sorted(circles, key=lambda item: -item['r']):
        placed = False
        for group in groups:
            if math.hypot(group['cx'] - circle['cx'], group['cy'] - circle['cy']) <= tolerance:
                group['radii'].append(circle['r'])
                group['layer'] = circle.get('layer', group.get('layer'))
                placed = True
                break
        if not placed:
            groups.append({'cx': circle['cx'], 'cy': circle['cy'], 'radii': [circle['r']],
                           'layer': circle.get('layer')})
    result = []
    for group in groups:
        radii = sorted(set(round(r, 5) for r in group['radii']), reverse=True)
        result.append({'cx': group['cx'], 'cy': group['cy'], 'radii': radii,
                       'outerR': radii[0], 'innerR': radii[-1] if len(radii) > 1 else None,
                       'layer': group.get('layer')})
    return result


def polygon_hole_ok(points, area, min_area=20.0):
    if len(points) < 4 or area < min_area:
        return False
    return True


def map_features(views, profile, counterbore_ratio=COUNTERBORE_DEPTH_RATIO):
    """
    返回切除特征（零件坐标）与计数/假设
    """
    warnings = []
    assumptions = []
    thickness = profile.get('thicknessMm') or 1.0
    front = view_by_role(views, 'front')
    top = view_by_role(views, 'top')
    bottom = view_by_role(views, 'bottom')
    if front is None:
        raise RuntimeError('没有主视图，无法映射腹板特征')
    if top is None or bottom is None:
        warnings.append('缺少上/下翼缘视图，翼缘孔可能不完整')

    features = {'webOpenings': [], 'webHoles': [], 'flangeHoles': {'top': [], 'bottom': []}}

    # 主视图：腹板开口（内环）与圆孔
    front_circles = [{'cx': circle['cx'], 'cy': circle['cy'], 'r': circle['r']}
                     for circle in front.get('circles') or []]
    # 原生圆 -> 腹板圆孔（主视图上的圆即腹板通孔）
    for circle in front_circles:
        features['webHoles'].append({
            'type': 'circle', 'diameterMm': round(2 * circle['r'], 4),
            'xMm': round(circle['cx'], 4), 'yMm': round(circle['cy'], 4),
            'axis': 'Z', 'through': True, 'source': 'front-view-circle'})
    seen_polygons = []
    for loop in front.get('innerLoops') or []:
        points = loop['points']
        area = loop.get('areaMm2') or abs(geom2d.polygon_area(points))
        if not polygon_hole_ok(points, area):
            continue
        bbox = geom2d.polygon_bbox(points)
        width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
        # 圆形内环（图纸上圆孔也会被提取成内环）：交给上面的原生圆处理
        if width > 1e-6 and height > 1e-6:
            circularity = area / (math.pi * (width / 2.0) * (height / 2.0))
            center_x, center_y = (bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0
            if circularity >= 0.92 and abs(width - height) <= 0.05 * max(width, height):
                near_circle = any(math.hypot(center_x - circle['cx'], center_y - circle['cy'])
                                  <= max(0.6 * circle['r'], 0.5) for circle in front_circles)
                if near_circle or not front_circles:
                    continue
        # 同一闭环的正反两次追踪会得到两个 bbox/面积几乎相同的面：去重
        duplicated = False
        for kept in seen_polygons:
            kept_box, kept_area = kept
            if max(abs(a - b) for a, b in zip(bbox, kept_box)) <= 0.3 and \
                    abs(area - kept_area) <= 0.02 * max(area, kept_area):
                duplicated = True
                break
        if duplicated:
            continue
        seen_polygons.append((bbox, area))
        features['webOpenings'].append({
            'type': 'polygon', 'pointsMm': [[round(point[0], 4), round(point[1], 4)] for point in points],
            'areaMm2': round(area, 3), 'axis': 'Z', 'through': True,
            'bboxMm': [round(value, 4) for value in bbox],
            'source': 'front-view-inner-loop'})

    # 翼缘视图：圆孔 + 沉孔
    # 由上视图（主视图上方）映射上翼缘，下视图映射下翼缘；v -> Z 方向见模块 docstring
    for role, flange_key, depth_mode in (('top', 'top', 'flip'), ('bottom', 'bottom', 'direct')):
        view = view_by_role(views, role)
        if view is None:
            continue
        view_height = view['bboxMm'][1]
        circles = [{'cx': circle['cx'], 'cy': circle['cy'], 'r': circle['r'],
                    'layer': circle.get('layer')} for circle in view.get('circles') or []]
        groups = dedupe_concentric(circles)
        for group in groups:
            depth = (view_height - group['cy']) if depth_mode == 'flip' else group['cy']
            hole = {
                'type': 'counterbore' if group['innerR'] is not None else 'circle',
                'xMm': round(group['cx'], 4),
                'depthMm': round(depth, 4),
                'outerDiameterMm': round(2 * group['outerR'], 4),
                'outerRadiusMm': round(group['outerR'], 4),
                'throughDiameterMm': round(2 * group['innerR'], 4) if group['innerR'] is not None else None,
                'axis': 'Y',
                'flange': flange_key,
                'counterboreDepthMm': round(thickness * counterbore_ratio, 4) if group['innerR'] is not None else None,
                'counterboreFrom': '+Y(上表面)' if flange_key == 'top' else '-Y(下表面)',
                'source': '%s-view-%s' % (role, 'stepped' if group['innerR'] is not None else 'plain'),
                'radiiMm': group['radii'],
            }
            features['flangeHoles'][flange_key].append(hole)
        assumptions.append('%s 视图（%s）轴向图：u->X，v->Z %s；同心圆按阶梯孔处理（沉孔深 %.2fmm）'
                           % (role, view['id'], '反向(Z=%.1f-v)' % view_height if depth_mode == 'flip'
                              else '正向(Z=v)', thickness * counterbore_ratio)
                           if groups else '%s 视图（%s）无圆孔' % (role, view['id']))

    # 计数与自检
    counts = {
        'webOpenings': len(features['webOpenings']),
        'webHoles': len(features['webHoles']),
        'flangeHolesTop': len(features['flangeHoles']['top']),
        'flangeHolesBottom': len(features['flangeHoles']['bottom']),
        'flangeHolesTotal': len(features['flangeHoles']['top']) + len(features['flangeHoles']['bottom']),
        'rawFlangeCirclesTop': len(top.get('circles') or []) if top else 0,
        'rawFlangeCirclesBottom': len(bottom.get('circles') or []) if bottom else 0,
    }
    # 镜像/重复去重说明
    back = view_by_role(views, 'back')
    if back is not None:
        counts['backViewCircles'] = len(back.get('circles') or [])
        counts['backViewInnerLoops'] = len(back.get('innerLoops') or [])
        assumptions.append('后视图与主视图是同一组腹板孔/开口的镜像投影，只按主视图切一次，避免重复；'
                           '后视图圆孔数 %d、内环数 %d 仅作交叉校验'
                           % (counts['backViewCircles'], counts['backViewInnerLoops']))
    if top is not None and bottom is not None:
        assumptions.append('上翼缘孔按上视图 %d 个原始圆去重为 %d 个孔；下翼缘按下视图 %d 个原始圆去重为 %d 个孔'
                           % (counts['rawFlangeCirclesTop'], counts['flangeHolesTop'],
                              counts['rawFlangeCirclesBottom'], counts['flangeHolesBottom']))
    length = front['bboxMm'][0]
    return {
        'ok': True,
        'lengthMm': round(length, 4),
        'coordinateMapping': {
            'front': 'u->X, v->Y, 切除方向 +Z（腹板）',
            'top': 'u->X, v->Z 反向（Z=%.2f-v），切除方向 -Y（上翼缘）' % (top['bboxMm'][1] if top else 0),
            'bottom': 'u->X, v->Z 正向（Z=v），切除方向 +Y（下翼缘）',
        },
        'thicknessMm': round(thickness, 4),
        'features': features,
        'counts': counts,
        'assumptions': assumptions,
        'warnings': warnings,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='视图内环/圆 -> 零件孔映射')
    parser.add_argument('--views', required=True)
    parser.add_argument('--profile', required=True)
    parser.add_argument('--outdir', required=True)
    args = parser.parse_args(argv)
    try:
        with open(args.views, 'r', encoding='utf-8') as handle:
            views_payload = json.load(handle)
        with open(args.profile, 'r', encoding='utf-8') as handle:
            profile = json.load(handle)
        result = map_features(views_payload.get('views') or [], profile)
    except Exception as error:  # noqa: BLE001
        emit({'ok': False, 'error': str(error)})
        return 1
    os.makedirs(args.outdir, exist_ok=True)
    with open(os.path.join(args.outdir, 'holes.json'), 'w', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False, indent=1)
    emit({'ok': True, 'holesJson': os.path.join(os.path.abspath(args.outdir), 'holes.json'),
          'counts': result['counts'], 'warnings': result['warnings'], 'assumptions': result['assumptions']})
    return 0


if __name__ == '__main__':
    sys.exit(main())
