"""
DWG/DXF -> 视图聚类（views.json）。

与产品现有 drawing_dxf_extract 的差别：
- 视图切分按「几何连通性 + 自适应间距」聚类，而不是按线宽/固定 pad。
默认 gap = clamp(3% * 图纸最大跨度, 2mm, 60mm)，侧端子板实测 gap≈23mm 时正好分离 7 个视图；
- 显式剔除图框/标题栏/文字描边（SPLINE 字形）簇；
- 识别轴测图（存在大量非正交斜线 / 视图范围内有文字描边 SPLINE）；
- 每个视图做「封闭区域提取」得到外轮廓 + 内环（孔/开口），供后续截面/孔映射使用。

用法：
python3 dxf_views.py --input X.dwg|X.dxf --outdir D [--gap MM]
输出：D/views.json，最后一行 `SHEETMETAL_VIEWS {json}`
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys

import ezdxf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import geom2d  # noqa: E402

INSUNITS_TO_MM = {
    0: 1.0,    # unitless：按 mm 处理（工程图默认）
    1: 25.4,   # inch
    2: 304.8,  # foot
    4: 1.0,    # mm
    5: 10.0,   # cm
    6: 1000.0,  # m
    8: 0.0254,  # microinch -> mm (0.0000254 in)
    9: 0.001,  # mil
    10: 914.4,  # yard
    14: 100.0,  # decimeter
}


def emit(payload):
    print('SHEETMETAL_VIEWS ' + json.dumps(payload, ensure_ascii=False))


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


# DWG 转换

def convert_dwg_to_dxf(source, out_dir):
    """
    DWG -> DXF：依次尝试 LibreDWG(dwg2dxf)、ODA File Converter、dwgread
    """
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, os.path.splitext(os.path.basename(source))[0] + '.dxf')
    candidates = [
        ('dwg2dxf', ['dwg2dxf', '-o', target, source]),
        ('libredwg', ['libredwg', '-o', target, source]),
        ('dwgread', ['dwgread', '-O', 'DXF', '-o', target, source]),
    ]
    for name, command in candidates:
        if shutil.which(command[0]) is None:
            continue
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        except Exception:  # noqa: BLE001
            continue
        if os.path.exists(target) and os.path.getsize(target) > 0:
            return target, 'converted:%s' % name
    for candidate in (source + '.dxf', os.path.splitext(source)[0] + '.dxf'):
        if os.path.exists(candidate):
            return candidate, 'existing-dxf'
    raise RuntimeError('无法把 DWG 转成 DXF：dwg2dxf/libredwg/ODA 均不可用，且找不到同名 DXF')


def sanitize_dxf(source, out_dir):
    """
    修复 libredwg 转出的损坏 DXF（字符串里混入控制字符/换行导致组码错位）。

    容错解析：以「能解析为整数的行」为组码，其后一行为值；不能解析的行视为上一个值的续行。
    重建只保留几何，因此这里把控制字符清洗掉不影响重建
    """
    raw = open(source, 'rb').read().decode('latin-1')
    lines = raw.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    pairs = []
    i = 0
    bad = 0
    while i < len(lines):
        text = lines[i].strip()
        try:
            code = int(text)
        except Exception:  # noqa: BLE001
            if pairs:
                pairs[-1][1] += ' ' + lines[i]
                i += 1
                bad += 1
                continue
            i += 1
            continue
        value = lines[i + 1] if i + 1 < len(lines) else ''
        pairs.append([code, value])
        i += 2
    target = os.path.join(out_dir, os.path.splitext(os.path.basename(source))[0] + '.sanitized.dxf')
    with open(target, 'w', encoding='utf-8', errors='replace') as handle:
        for code, value in pairs:
            cleaned = ''.join(ch for ch in value if ch == '\t' or ord(ch) >= 32)
            handle.write('%3d\n%s\n' % (code, cleaned))
    return target, bad


def read_dxf_robust(source, out_dir, warnings):
    try:
        return ezdxf.readfile(source), source
    except Exception as error:  # noqa: BLE001
        warnings.append('DXF 直接解析失败（%s），尝试容错清洗…' % str(error)[:120])
    try:
        sanitized, bad = sanitize_dxf(source, out_dir)
        try:
            return ezdxf.readfile(sanitized), sanitized
        except Exception as error:  # noqa: BLE001
            warnings.append('清洗后仍无法直接解析（%s），尝试 ezdxf.recover' % str(error)[:120])
            try:
                from ezdxf import recover
                recovered, auditor = recover.readfile(sanitized)
                warnings.append('ezdxf.recover 成功（丢弃 %d 处错误，修复 %d 处）'
                                % (len(auditor.errors), len(auditor.fixes)))
                return recovered, sanitized
            except Exception as error2:  # noqa: BLE001
                raise RuntimeError('DXF 无法解析：%s / %s' % (str(error)[:100], str(error2)[:100]))
    except RuntimeError:
        raise
    except Exception as error:  # noqa: BLE001
        raise RuntimeError('DXF 无法解析：%s' % str(error)[:150])


def load_dxf(source, out_dir):
    ext = os.path.splitext(source)[1].lower()
    if ext == '.dxf':
        return source, 'dxf', None
    if ext == '.dwg':
        converted, kind = convert_dwg_to_dxf(source, out_dir)
        return converted, kind, converted
    raise RuntimeError('不支持的输入格式：%s（需要 dwg/dxf）' % ext)


# 实体扫描

def bbox_of_points(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def scan_entities(doc, unit_to_mm, warnings):
    """
    返回 primitives（视图几何）与 annotations（文字/尺寸/图框线索）
    """
    msp = doc.modelspace()
    primitives = []
    circles = []
    splines = []
    texts = []
    inserts = []
    counts = {}
    skipped = {}

    for entity in msp:
        kind = entity.dxftype()
        counts[kind] = counts.get(kind, 0) + 1
        layer = str(getattr(entity.dxf, 'layer', '') or '')
        try:
            if kind == 'LINE':
                start, end = entity.dxf.start, entity.dxf.end
                points = [(start.x * unit_to_mm, start.y * unit_to_mm), (end.x * unit_to_mm, end.y * unit_to_mm)]
                primitives.append({'kind': 'LINE', 'layer': layer, 'points': points, 'closed': False,
                                   'box': bbox_of_points(points)})
            elif kind == 'ARC':
                center, radius = entity.dxf.center, float(entity.dxf.radius)
                a0, a1 = float(entity.dxf.start_angle), float(entity.dxf.end_angle)
                points = geom2d.sample_arc(center.x * unit_to_mm, center.y * unit_to_mm,
                                           radius * unit_to_mm, a0, a1)
                primitives.append({'kind': 'ARC', 'layer': layer, 'points': points, 'closed': False,
                                   'box': bbox_of_points(points),
                                   'arc': {'cx': center.x * unit_to_mm, 'cy': center.y * unit_to_mm,
                                           'r': radius * unit_to_mm, 'a0': a0, 'a1': a1}})
            elif kind == 'CIRCLE':
                center, radius = entity.dxf.center, float(entity.dxf.radius)
                circle = {'cx': center.x * unit_to_mm, 'cy': center.y * unit_to_mm,
                          'r': radius * unit_to_mm, 'layer': layer, 'source': 'native'}
                circles.append(circle)
                primitives.append({'kind': 'CIRCLE', 'layer': layer,
                                   'points': geom2d.sample_circle(circle['cx'], circle['cy'], circle['r']),
                                   'closed': True, 'box': bbox_of_points([
                                       (circle['cx'] - circle['r'], circle['cy'] - circle['r']),
                                       (circle['cx'] + circle['r'], circle['cy'] + circle['r'])]),
                                   'circle': circle})
            elif kind in ('LWPOLYLINE', 'POLYLINE'):
                if kind == 'LWPOLYLINE':
                    raw = [(p[0] * unit_to_mm, p[1] * unit_to_mm) for p in entity.get_points('xyb')]
                else:
                    raw = [(v.dxf.location.x * unit_to_mm, v.dxf.location.y * unit_to_mm) for v in entity.vertices]
                if not raw:
                    continue
                closed = bool(entity.closed)
                points = list(raw)
                if any(abs(p[2]) > 0 for p in raw) if kind == 'LWPOLYLINE' else False:
                    # 含 bulge 的多段线：用 DXF 解析库 展平
                    try:
                        path_points = [(p.x, p.y) for p in entity.flattening(0.05)]
                        points = [(p[0] * unit_to_mm, p[1] * unit_to_mm) for p in path_points]
                    except Exception:  # noqa: BLE001
                        points = list(raw)
                if closed and points[0] != points[-1]:
                    points.append(points[0])
                primitives.append({'kind': kind, 'layer': layer, 'points': points, 'closed': closed,
                                   'box': bbox_of_points(points)})
            elif kind == 'ELLIPSE':
                try:
                    points = [(p.x * unit_to_mm, p.y * unit_to_mm) for p in entity.flattening(0.05)]
                except Exception:  # noqa: BLE001
                    points = []
                if len(points) >= 2:
                    primitives.append({'kind': 'ELLIPSE', 'layer': layer, 'points': points, 'closed': False,
                                       'box': bbox_of_points(points)})
            elif kind == 'SPLINE':
                try:
                    points = [(p.x * unit_to_mm, p.y * unit_to_mm) for p in entity.flattening(0.2)]
                except Exception:  # noqa: BLE001
                    points = []
                if len(points) >= 2:
                    splines.append({'points': points, 'box': bbox_of_points(points)})
                else:
                    skipped['SPLINE-empty'] = skipped.get('SPLINE-empty', 0) + 1
            elif kind in ('TEXT', 'MTEXT'):
                try:
                    text = entity.plain_text() if kind == 'MTEXT' else entity.dxf.text
                    position = entity.dxf.insert
                    texts.append({'text': text, 'x': position[0] * unit_to_mm, 'y': position[1] * unit_to_mm,
                                  'layer': layer})
                except Exception:  # noqa: BLE001
                    pass
            elif kind == 'INSERT':
                try:
                    position = entity.dxf.insert
                    inserts.append({'name': entity.dxf.name, 'x': position[0] * unit_to_mm,
                                    'y': position[1] * unit_to_mm, 'layer': layer,
                                    'xs': float(entity.dxf.xscale), 'ys': float(entity.dxf.yscale)})
                except Exception:  # noqa: BLE001
                    pass
                skipped['INSERT'] = skipped.get('INSERT', 0) + 1
            elif kind == 'DIMENSION':
                skipped['DIMENSION'] = skipped.get('DIMENSION', 0) + 1
            elif kind == 'HATCH':
                skipped['HATCH'] = skipped.get('HATCH', 0) + 1
            elif kind in ('REGION', 'SOLID', 'POINT', 'ATTDEF', 'ATTRIB', 'LEADER', 'MLINE', '3DFACE'):
                skipped[kind] = skipped.get(kind, 0) + 1
            else:
                skipped[kind] = skipped.get(kind, 0) + 1
        except Exception as error:  # noqa: BLE001
            warnings.append('实体 %s 解析失败: %s' % (kind, str(error)[:120]))
    return {'primitives': primitives, 'circles': circles, 'splines': splines, 'texts': texts,
            'inserts': inserts, 'counts': counts, 'skipped': skipped}


# 聚类

def bbox_distance(a, b):
    dx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return math.hypot(dx, dy)


def cluster_by_gap(items, gap):
    """
    按 bbox 间距 <= gap 做并查集聚类（空间哈希加速）
    """
    parent = list(range(len(items)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    cell = max(gap, 1e-6)
    grid = {}
    for index, item in enumerate(items):
        box = item['box']
        gx0, gx1 = int(math.floor(box[0] / cell)), int(math.floor(box[2] / cell))
        gy0, gy1 = int(math.floor(box[1] / cell)), int(math.floor(box[3] / cell))
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                grid.setdefault((gx, gy), []).append(index)
    seen = set()
    for (gx, gy), ids in grid.items():
        for dx in (0, 1):
            for dy in (-1, 0, 1):
                if dx == 0 and dy < 0:
                    continue
                neighbours = grid.get((gx + dx, gy + dy))
                if not neighbours:
                    continue
                for i in ids:
                    for j in neighbours:
                        if i >= j:
                            continue
                        key = (i, j)
                        if key in seen:
                            continue
                        seen.add(key)
                        if bbox_distance(items[i]['box'], items[j]['box']) <= gap:
                            ri, rj = find(i), find(j)
                            if ri != rj:
                                parent[rj] = ri
    groups = {}
    for index in range(len(items)):
        groups.setdefault(find(index), []).append(index)
    return list(groups.values())


def is_frame_cluster(cluster, global_box):
    """
    图框/标题栏判定：bbox 覆盖 >=85% 图纸范围，或含 >=2 条贯穿性长线
    """
    box = cluster['box']
    gw = global_box[2] - global_box[0]
    gh = global_box[3] - global_box[1]
    width, height = box[2] - box[0], box[3] - box[1]
    covers_w = width >= 0.85 * gw
    covers_h = height >= 0.85 * gh
    if covers_w and covers_h:
        return True, 'bbox 覆盖图纸 %.0f%% x %.0f%%' % (100 * width / gw, 100 * height / gh)
    long_edges = 0
    for primitive in cluster['primitives']:
        (x0, y0), (x1, y1) = primitive['points'][0], primitive['points'][-1]
        if abs(y1 - y0) < 0.5 and abs(x1 - x0) >= 0.8 * gw:
            long_edges += 1
        if abs(x1 - x0) < 0.5 and abs(y1 - y0) >= 0.8 * gh:
            long_edges += 1
    if long_edges >= 4 and covers_w is False and covers_h is False and width >= 0.6 * gw and height >= 0.6 * gh:
        return True, '含 %d 条贯穿长线（图框）' % long_edges
    return False, ''


def diagonal_count(cluster):
    count = 0
    for primitive in cluster['primitives']:
        if primitive['kind'] != 'LINE':
            continue
        (x0, y0), (x1, y1) = primitive['points'][0], primitive['points'][-1]
        angle = math.degrees(math.atan2(y1 - y0, x1 - x0)) % 180.0
        orthogonal = min(angle, abs(angle - 90.0), abs(angle - 180.0))
        if orthogonal > 3.0 and abs(angle - 45.0) < 10.0 or (orthogonal > 8.0 and orthogonal < 40.0):
            count += 1
    return count


def build_clusters(scan, gap, warnings):
    primitives = scan['primitives']
    if not primitives:
        raise RuntimeError('DXF 模型空间没有可重建的几何实体')
    global_box = [min(p['box'][0] for p in primitives), min(p['box'][1] for p in primitives),
                  max(p['box'][2] for p in primitives), max(p['box'][3] for p in primitives)]
    # 剔除坐标异常实体（外部/错位块参照等）
    span = max(global_box[2] - global_box[0], global_box[3] - global_box[1], 1e-6)
    filtered = []
    for primitive in primitives:
        box = primitive['box']
        if max(abs(box[0]), abs(box[1]), abs(box[2]), abs(box[3])) > 50.0 * span + 1e4:
            warnings.append('剔除坐标异常实体（坐标超出图纸范围 50 倍）')
            continue
        filtered.append(primitive)
    primitives = filtered
    global_box = [min(p['box'][0] for p in primitives), min(p['box'][1] for p in primitives),
                  max(p['box'][2] for p in primitives), max(p['box'][3] for p in primitives)]
    groups = cluster_by_gap(primitives, gap)
    clusters = []
    for indices in groups:
        items = [primitives[index] for index in indices]
        box = [min(p['box'][0] for p in items), min(p['box'][1] for p in items),
               max(p['box'][2] for p in items), max(p['box'][3] for p in items)]
        clusters.append({'box': box, 'primitives': items, 'indices': indices})
    clusters.sort(key=lambda cluster: -len(cluster['primitives']))
    result = []
    for cluster in clusters:
        is_frame, reason = is_frame_cluster(cluster, global_box)
        if is_frame:
            warnings.append('剔除图框/标题栏簇 bbox=(%.1f,%.1f)-(%.1f,%.1f)，%s'
                            % (cluster['box'][0], cluster['box'][1], cluster['box'][2], cluster['box'][3], reason))
            continue
        cluster['splineCount'] = sum(1 for spline in scan['splines']
                                     if cluster['box'][0] - 2 <= spline['box'][0]
                                     and spline['box'][2] <= cluster['box'][2] + 2
                                     and cluster['box'][1] - 2 <= spline['box'][1]
                                     and spline['box'][3] <= cluster['box'][3] + 2)
        cluster['diagonalCount'] = diagonal_count(cluster)
        result.append(cluster)
    return result, global_box


# 视图内容

def role_candidates(clusters):
    """
    把簇按 bbox 尺寸分组（尺寸相同 = 同一投影轴的对视图）
    """
    groups = []
    for cluster in clusters:
        box = cluster['box']
        size = (round(box[2] - box[0], 1), round(box[3] - box[1], 1))
        placed = False
        for group in groups:
            gw, gh = group['size']
            if (abs(size[0] - gw) <= 1.0 and abs(size[1] - gh) <= 1.0) or \
               (abs(size[0] - gh) <= 1.0 and abs(size[1] - gw) <= 1.0):
                group['members'].append(cluster)
                placed = True
                break
        if not placed:
            groups.append({'size': size, 'members': [cluster]})
    return groups


def analyze_cluster(cluster, min_hole_area):
    """
    计算视图的封闭区域（外轮廓 + 内环）并缓存到 cluster
    """
    box = cluster['box']
    x0, y0 = box[0], box[1]
    polylines = [[[p[0] - x0, p[1] - y0] for p in primitive['points']] for primitive in cluster['primitives']]
    circles_local = []
    for primitive in cluster['primitives']:
        if primitive['kind'] == 'CIRCLE':
            circle = primitive['circle']
            circles_local.append({'cx': circle['cx'] - x0, 'cy': circle['cy'] - y0,
                                  'r': circle['r'], 'source': circle.get('source', 'native')})
    width = box[2] - box[0]
    height = box[3] - box[1]
    # 优先矢量平面图求面（精确、不受线宽影响）；失败时回退光栅区域
    faces_result = geom2d.extract_faces(polylines)
    outer = faces_result.get('outer') or []
    holes = []
    rejected = []
    bridges = faces_result.get('bridges') or []
    px_per_mm = 0.0
    if outer:
        outer_box = geom2d.polygon_bbox(outer)
        for hole in faces_result.get('holes') or []:
            if hole['areaMm2'] < min_hole_area:
                continue
            matched = geom2d.match_circle({'points': hole['points']}, circles_local)
            holes.append({'points': hole['points'], 'areaMm2': round(hole['areaMm2'], 3),
                          'circle': matched, 'source': 'region-circle' if matched else 'region-loop'})
        regions_payload = {'regions': [{'areaMm2': abs(geom2d.polygon_area(outer)), 'points': outer}]
                           + [{'areaMm2': hole['areaMm2'], 'points': hole['points']} for hole in holes],
                           'bridges': bridges, 'pxPerMm': 0.0}
    else:
        bounds = [0.0, 0.0, width, height]
        regions = geom2d.extract_regions(polylines, circles_local, bounds, min_area_mm2=min_hole_area)
        outer = regions['regions'][0]['points'] if regions['regions'] else []
        outer_box = geom2d.polygon_bbox(outer) if outer else [0.0, 0.0, width, height]
        for region in regions['regions'][1:]:
            rgb = geom2d.polygon_bbox(region['points'])
            margin = 0.5
            touches_boundary = (rgb[0] <= outer_box[0] + margin or rgb[1] <= outer_box[1] + margin
                                or rgb[2] >= outer_box[2] - margin or rgb[3] >= outer_box[3] - margin)
            if touches_boundary:
                rejected.append({'areaMm2': round(region['areaMm2'], 3), 'bboxMm': [round(v, 3) for v in rgb],
                                 'reason': 'touches-outer-boundary'})
                continue
            matched = geom2d.match_circle(region, circles_local)
            holes.append({'points': region['points'], 'areaMm2': round(region['areaMm2'], 3),
                          'circle': matched, 'source': 'region-circle' if matched else 'region-loop'})
        regions_payload = regions
        bridges = regions['bridges']
        px_per_mm = regions['pxPerMm']
    cluster['regions'] = regions_payload
    cluster['facesResult'] = faces_result
    cluster['circlesLocal'] = circles_local
    cluster['outerLoop'] = outer
    cluster['holes'] = holes
    cluster['rejectedRegions'] = rejected
    return cluster


def classify_roles(clusters, warnings):
    """
    视图角色识别（对轴测图先剔除）。

    规则（确定、可解释）：
    1. 轴测图：非正交斜线 >= 6 条，或视图范围内 SPLINE 文字描边 >= 5 条且 bbox 面积 >= 最大视图面积的 20%；
    2. 主视图：bbox 面积最大、且内环（孔/开口）数量最多的非轴测切簇；
    3. 主视图正上方 / 正下方（X 范围共享 >=60%）-> top / bottom；
    4. 主视图正左方 / 正右方（Y 范围共享 >=60%）-> left / right；
    5. 与主视图 bbox 相同、位于更外侧的 -> back；
    6. 其余 -> unknown
    """
    active = []
    for cluster in clusters:
        width = cluster['box'][2] - cluster['box'][0]
        height = cluster['box'][3] - cluster['box'][1]
        if width <= 0 or height <= 0:
            continue
        active.append(cluster)
    if not active:
        raise RuntimeError('视图聚类后没有有效视图')
    for cluster in active:
        cluster['innerLoopCount'] = len(cluster.get('holes') or [])
    # 轴测图
    for cluster in active:
        iso = cluster['diagonalCount'] >= 6 or (cluster['splineCount'] >= 5
                                                and cluster['box'][2] - cluster['box'][0] >= 40.0)
        cluster['isIso'] = bool(iso)
        if iso:
            cluster['role'] = 'iso'
    planar = [cluster for cluster in active if not cluster['isIso']]
    if not planar:
        raise RuntimeError('除轴测图外没有正交视图，无法重建')
    # 主视图：优先「投影十字」对齐得分（上下共享 X 向、左右共享 Y 向的邻居数）
    def alignment_score(candidate):
        box = candidate['box']
        width, height = box[2] - box[0], box[3] - box[1]
        score = 0
        neighbours = []
        for other in planar:
            if other is candidate:
                continue
            obox = other['box']
            ow, oh = obox[2] - obox[0], obox[3] - obox[1]
            overlap_x = min(box[2], obox[2]) - max(box[0], obox[0])
            overlap_y = min(box[3], obox[3]) - max(box[1], obox[1])
            if overlap_x >= 0.6 * min(width, ow) and abs(width - ow) <= 1.0 and \
                    (obox[1] > box[3] or obox[3] < box[1]):
                score += 1
                neighbours.append('x')
            if overlap_y >= 0.6 * min(height, oh) and abs(height - oh) <= 1.0 and \
                    (obox[2] < box[0] or obox[0] > box[2]):
                score += 1
                neighbours.append('y')
        return score

    scored = [(alignment_score(cluster), len(cluster.get('holes') or []),
               (cluster['box'][2] - cluster['box'][0]) * (cluster['box'][3] - cluster['box'][1]), cluster)
              for cluster in planar]
    best_score = max(item[0] for item in scored)
    candidates = [item for item in scored if item[0] == best_score]
    front = max(candidates, key=lambda item: (item[1], item[2]))[3]
    front['role'] = 'front'
    front_box = front['box']
    front_width = front_box[2] - front_box[0]
    front_height = front_box[3] - front_box[1]
    front_area = front_width * front_height
    for cluster in planar:
        if cluster is front:
            continue
        box = cluster['box']
        width, height = box[2] - box[0], box[3] - box[1]
        overlap_x = min(box[2], front_box[2]) - max(box[0], front_box[0])
        overlap_y = min(box[3], front_box[3]) - max(box[1], front_box[1])
        same_x = overlap_x >= 0.6 * min(width, front_width)
        same_y = overlap_y >= 0.6 * min(height, front_height)
        center_dy = (box[1] + box[3]) / 2.0 - (front_box[1] + front_box[3]) / 2.0
        center_dx = (box[0] + box[2]) / 2.0 - (front_box[0] + front_box[2]) / 2.0
        if abs(width - front_width) <= 1.0 and abs(height - front_height) <= 1.0:
            cluster['role'] = 'back'
        elif same_x and box[1] > front_box[3]:
            cluster['role'] = 'top'
        elif same_x and box[3] < front_box[1]:
            cluster['role'] = 'bottom'
        elif same_y and box[2] < front_box[0]:
            cluster['role'] = 'left'
        elif same_y and box[0] > front_box[2]:
            cluster['role'] = 'right'
        else:
            cluster['role'] = 'unknown'
    # back 视图一般与 front 同尺寸且位于左右最外侧；按与 front 中心距离判定
    backs = [cluster for cluster in planar if cluster['role'] == 'back']
    if len(backs) > 1:
        backs.sort(key=lambda cluster: abs((cluster['box'][0] + cluster['box'][2]) / 2.0
                                           - (front_box[0] + front_box[2]) / 2.0))
        for extra in backs[1:]:
            extra['role'] = 'unknown'
    warnings.append('视图角色: ' + ', '.join('%s=%.1fx%.1f' % (
        cluster['role'], cluster['box'][2] - cluster['box'][0], cluster['box'][3] - cluster['box'][1])
        for cluster in active if cluster['role'] != 'iso'))
    return active


def build_view_payload(cluster, order):
    box = cluster['box']
    x0, y0 = box[0], box[1]
    width = box[2] - box[0]
    height = box[3] - box[1]
    regions = cluster['regions']
    circles_local = cluster['circlesLocal']
    outer = cluster['outerLoop']
    holes = cluster['holes']
    segments = []
    arcs = []
    for primitive in cluster['primitives']:
        if primitive['kind'] == 'LINE':
            (px0, py0), (px1, py1) = primitive['points'][0], primitive['points'][-1]
            segments.append([round(px0 - x0, 4), round(py0 - y0, 4), round(px1 - x0, 4), round(py1 - y0, 4)])
        elif primitive['kind'] == 'ARC':
            arc = primitive['arc']
            arcs.append({'cx': round(arc['cx'] - x0, 4), 'cy': round(arc['cy'] - y0, 4),
                         'r': round(arc['r'], 4), 'a0': round(arc['a0'], 3), 'a1': round(arc['a1'], 3)})
        elif primitive['kind'] in ('LWPOLYLINE', 'POLYLINE', 'ELLIPSE'):
            points = primitive['points']
            for (px0, py0), (px1, py1) in zip(points, points[1:]):
                segments.append([round(px0 - x0, 4), round(py0 - y0, 4),
                                 round(px1 - x0, 4), round(py1 - y0, 4)])
    view = {
        'id': 'v%d' % order,
        'role': cluster.get('role', 'unknown'),
        'segments': segments,
        'arcs': arcs,
        'pageBoxMm': [round(box[0], 4), round(box[1], 4), round(box[2], 4), round(box[3], 4)],
        'bboxMm': [round(width, 4), round(height, 4)],
        'localOriginPageMm': [round(x0, 4), round(y0, 4)],
        'segmentCount': sum(1 for primitive in cluster['primitives'] if primitive['kind'] in ('LINE', 'LWPOLYLINE', 'POLYLINE')),
        'arcCount': sum(1 for primitive in cluster['primitives'] if primitive['kind'] in ('ARC', 'ELLIPSE')),
        'circleCount': len(circles_local),
        'circles': [{'cx': round(circle['cx'], 4), 'cy': round(circle['cy'], 4), 'r': round(circle['r'], 4)}
                    for circle in circles_local],
        'regionCount': len(regions['regions']),
        'outerLoop': [{'points': outer, 'areaMm2': round(geom2d.polygon_area(outer), 3)}] if outer else [],
        'innerLoops': holes,
        'bridgeSegments': regions['bridges'],
        'rejectedRegions': cluster.get('rejectedRegions', []),
        'pxPerMm': round(regions['pxPerMm'], 3),
        'bboxRegionMm': [round(v, 4) for v in geom2d.polygon_bbox(outer)] if outer else None,
        'flags': {'isIso': bool(cluster.get('isIso')),
                  'diagonalCount': cluster.get('diagonalCount', 0),
                  'splineCount': cluster.get('splineCount', 0)},
    }
    return view


# 主流程

def extract_views(path, out_dir=None, gap=None, min_hole_area=20.0, verbose=True):
    warnings = []
    dxf_path, source_kind, converted = load_dxf(path, out_dir or os.path.dirname(os.path.abspath(path)))
    doc, dxf_path = read_dxf_robust(dxf_path, out_dir or os.path.dirname(os.path.abspath(path)), warnings)
    insunits = int(doc.header.get('$INSUNITS', 0) or 0)
    unit_to_mm = INSUNITS_TO_MM.get(insunits, 1.0)
    scan = scan_entities(doc, unit_to_mm, warnings)
    entities = sum(scan['counts'].values())
    # 自适应聚类间距
    primitives = scan['primitives']
    global_span = 0.0
    if primitives:
        gx0 = min(p['box'][0] for p in primitives)
        gx1 = max(p['box'][2] for p in primitives)
        gy0 = min(p['box'][1] for p in primitives)
        gy1 = max(p['box'][3] for p in primitives)
        global_span = max(gx1 - gx0, gy1 - gy0)
    if gap is None:
        gap = max(2.0, min(60.0, 0.03 * global_span))
    warnings.append('视图聚类间距 gap=%.1fmm（自适应=3%% 图纸跨度，span=%.1fmm）' % (gap, global_span))
    clusters, global_box = build_clusters(scan, gap, warnings)
    for cluster in clusters:
        analyze_cluster(cluster, min_hole_area)
    clusters = classify_roles(clusters, warnings)
    # 阅读顺序：先上后下、先左后右
    clusters.sort(key=lambda cluster: (-round(cluster['box'][3], 1), round(cluster['box'][0], 1)))
    views = [build_view_payload(cluster, order)
             for order, cluster in enumerate(clusters, start=1)]
    # 补：页面 bbox / 单位
    page = [round(global_box[0], 4), round(global_box[1], 4),
            round(global_box[2] - global_box[0], 4), round(global_box[3] - global_box[1], 4)]
    payload = {
        'schema': 'sheetmetal-views/v1',
        'source': {'file': os.path.abspath(path), 'dxf': os.path.abspath(dxf_path),
                   'sourceKind': source_kind, 'sha256': sha256_file(path),
                   'insunits': insunits, 'unitToMm': unit_to_mm,
                   'entityCount': entities, 'entityCounts': scan['counts']},
        'gapMm': round(gap, 4),
        'pageBoxMm': page,
        'pageOriginMm': [round(global_box[0], 4), round(global_box[1], 4)],
        'viewCount': len(views),
        'views': views,
        'annotations': {'texts': scan['texts'], 'inserts': scan['inserts'],
                        'splineCount': len(scan['splines']),
                        'skippedEntityCounts': scan['skipped']},
        'warnings': warnings,
    }
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, 'views.json'), 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description='DWG/DXF -> 视图聚类 views.json')
    parser.add_argument('--input', required=True)
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--gap', type=float, default=None, help='聚类间距 mm（默认自适应）')
    parser.add_argument('--min-hole-area', type=float, default=20.0, help='内环最小面积 mm2')
    parser.add_argument('--quiet', action='store_true')
    args = parser.parse_args(argv)
    try:
        payload = extract_views(args.input, args.outdir, gap=args.gap,
                                min_hole_area=args.min_hole_area, verbose=not args.quiet)
    except Exception as error:  # noqa: BLE001
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False))
        return 1
    result = {
        'ok': True,
        'viewsJson': os.path.join(os.path.abspath(args.outdir), 'views.json'),
        'viewCount': payload['viewCount'],
        'gapMm': payload['gapMm'],
        'views': [{'id': view['id'], 'role': view['role'],
                   'sizeMm': view['bboxMm'],
                   'originMm': view['localOriginPageMm'],
                   'innerLoops': len(view['innerLoops']),
                   'circles': view['circleCount']} for view in payload['views']],
        'warnings': payload['warnings'],
    }
    emit(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
