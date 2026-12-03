r"""
DWG/DXF -> cad-ir/v1（视图切分 + mm 几何 + 尺寸解析 + 角色推断）。

CLI:
python3 ir_from_dxf.py --input X.dwg|X.dxf --outdir D [--no-preview] [--keep-splines]

设计（与产品 drawing_dxf.py 的差异）：
* 只借用其思路（ODA 转换、实体展开、端点吸附、视图聚类、圆/孔角色），不 import 产品代码；
* 每个视图输出 cad-ir/v1 的 segments/arcs/circles/loops（视图局部 mm 坐标，左下角为原点）；
* 轮廓闭合修复：端点按 0.02→0.1→0.3→1.0 mm 递进吸附，记录用到的容差；
* 图框/标题栏先按图层 + 长直线矩形 + 右下角标题文字三重判定再剔除；
* 尺寸来自 DIMENSION 实体测量值 + TEXT/MTEXT/块属性文字（Ø/R/t=/厚/角度/计数）；
* 标题栏块属性 \M+nXXXX 转义按 GBK 解码（材料 T1.0SGCC镀锌板 -> 板厚 1.0）。
输出最后一行：CORE_IR_RESULT {json}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback

MARKER = 'CORE_IR_RESULT '
SCHEMA = 'cad-ir/v1'
UNIT_TO_MM = {0: None, 1: 25.4, 2: 304.8, 3: 160934.4, 4: 1.0, 5: 10.0, 6: 1000.0,
              7: 1000000.0, 8: 0.0254, 9: 0.001, 10: 914.4, 11: 1e-7, 12: 1e-6, 13: 1e-5,
              14: 100.0, 15: 10000.0, 16: 1e11, 17: 0.0001}

ODA_CANDIDATES = [
    os.environ.get('ODA_FILE_CONVERTER', '').strip(),
    '/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter',
    '/Applications/ODAFileConverter 25.4.app/Contents/MacOS/ODAFileConverter',
    '/Applications/ODAFileConverter 25.12.app/Contents/MacOS/ODAFileConverter',
    '/opt/homebrew/bin/ODAFileConverter',
    '/usr/local/bin/ODAFileConverter',
]
LIBREDWG_CANDIDATES = [os.environ.get('DWG2DXF', '').strip(), 'dwg2dxf', '/opt/homebrew/bin/dwg2dxf',
                       '/usr/local/bin/dwg2dxf']

FRAME_LAYER_NAMES = ('FRAME', 'TITLE', 'TITLEBLOCK', '图框', '标题栏', '边框')
CENTER_LAYER_NAMES = ('CENTER', 'CENTRE', '中心线', '中心', 'CENTERLINE')
DIM_LAYER_NAMES = ('DIM', 'DIMENSION', '标注', '尺寸')

# 基础


def emit(payload):
    print(MARKER + json.dumps(payload, ensure_ascii=False))


def plain_text(value):
    r"""
    DXF 文字转义清理（\P、\pxqc;、{}、%%c 等）+ \M+nXXXX GBK 解码
    """
    text = str(value or '')
    text = text.replace('\\P', ' ').replace('\\p', ' ')

    def decode_unicode_escape(match):
        code_page = match.group(1)
        hex_text = match.group(2)
        try:
            raw = bytes.fromhex(hex_text)
        except ValueError:
            return ''
        for encoding in ('gbk', 'cp936', 'big5', 'shift_jis'):
            try:
                return raw.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
        return ''

    text = re.sub(r'\\\\?M\+([0-9A-Fa-f])([0-9A-Fa-f]{4})', decode_unicode_escape, text)
    text = re.sub(r'\\[A-Za-z][^;]*;', '', text)
    text = re.sub(r'\{[^{}]*\}', '', text)
    text = text.replace('%%d', '°').replace('%%D', '°')
    text = text.replace('%%c', 'Ø').replace('%%C', 'Ø')
    text = text.replace('%%p', '±').replace('%%P', '±')
    return re.sub(r'\s+', ' ', text).strip()


def find_first(candidates):
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    for candidate in candidates:
        if candidate and os.path.basename(candidate) == candidate:
            resolved = shutil.which(candidate)
            if resolved:
                return resolved
    return None


def run_command(command, timeout=300):
    process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    return {
        'returncode': process.returncode,
        'stdout': process.stdout.decode('utf-8', 'replace')[-1500:],
        'stderr': process.stderr.decode('utf-8', 'replace')[-1500:],
    }


def convert_dwg(source, out_dir):
    """
    DWG -> DXF：ODA 优先，LibreDWG 兜底。返回 (dxf_path, converter, warnings, attempts)
    """
    attempts = []
    os.makedirs(out_dir, exist_ok=True)
    oda = find_first(ODA_CANDIDATES)
    if oda:
        work_in = tempfile.mkdtemp(prefix='core-dwg-in-')
        try:
            shutil.copyfile(source, os.path.join(work_in, os.path.basename(source)))
            command = [oda, work_in, out_dir, 'ACAD2018', 'DXF', '0', '1', '*.DWG']
            result = run_command(command, timeout=600)
            candidates = [os.path.join(out_dir, name) for name in os.listdir(out_dir)
                          if name.lower().endswith('.dxf')]
            # ODA 会把文件名转成 CAPS，取最新一个
            if candidates:
                target = max(candidates, key=os.path.getmtime)
                if os.path.getsize(target) > 200:
                    return target, 'oda', [], attempts
            attempts.append({'converter': 'oda', 'error': (result.get('stderr') or '')[-300:]})
        except Exception as error:  # noqa: BLE001
            attempts.append({'converter': 'oda', 'error': str(error)[:300]})
        finally:
            shutil.rmtree(work_in, ignore_errors=True)
    else:
        attempts.append({'converter': 'oda', 'error': '未找到 ODAFileConverter'})
    dwg2dxf = find_first(LIBREDWG_CANDIDATES)
    if dwg2dxf:
        stem = os.path.splitext(os.path.basename(source))[0]
        for minimal in (False, True):
            target = os.path.join(out_dir, stem + ('-min.dxf' if minimal else '.dxf'))
            command = [dwg2dxf, '-y'] + (['-m'] if minimal else []) + ['-o', target, source]
            try:
                result = run_command(command, timeout=300)
                if os.path.isfile(target) and os.path.getsize(target) > 200:
                    return target, 'libredwg-min' if minimal else 'libredwg', ['LibreDWG 转换可能丢块/属性'], attempts
                attempts.append({'converter': 'libredwg-min' if minimal else 'libredwg',
                                 'error': (result.get('stderr') or '')[-300:]})
            except Exception as error:  # noqa: BLE001
                attempts.append({'converter': 'libredwg', 'error': str(error)[:300]})
    else:
        attempts.append({'converter': 'libredwg', 'error': '未找到 dwg2dxf'})
    raise RuntimeError('DWG 转换失败：' + json.dumps(attempts, ensure_ascii=False)[:800])


# 实体扫描


def load_dxf(path):
    import ezdxf
    try:
        return ezdxf.readfile(path), None
    except Exception as error:  # noqa: BLE001
        try:
            from ezdxf import recover
            doc, auditor = recover.readfile(path)
            return doc, 'DXF 需要 recover 模式：%s' % str(error)[:160]
        except Exception as error2:  # noqa: BLE001
            raise RuntimeError('DXF 不可读：%s / recover: %s' % (str(error)[:200], str(error2)[:200]))


def polyline_points(vertices, closed):
    """
    [(x,y,bulge)] -> 展开 bulge 圆弧后的折线点 [(x,y)]
    """
    if not vertices:
        return []
    points = [(float(vertices[0][0]), float(vertices[0][1]))]
    count = len(vertices)
    for index, (x, y, bulge) in enumerate(vertices):
        if index + 1 < count:
            nx, ny = float(vertices[index + 1][0]), float(vertices[index + 1][1])
        elif closed and count >= 2:
            nx, ny = float(vertices[0][0]), float(vertices[0][1])
        else:
            break
        bulge = float(bulge or 0.0)
        if abs(bulge) > 1e-9:
            try:
                from ezdxf.math import bulge_to_arc
                center, start_angle, end_angle, radius = bulge_to_arc((float(x), float(y)), (nx, ny), bulge)
                sweep = end_angle - start_angle
                while sweep <= 0:
                    sweep += 2 * math.pi
                steps = max(4, int(abs(sweep) / (math.pi / 16.0)))
                for step in range(1, steps + 1):
                    angle = start_angle + sweep * step / steps
                    points.append((center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle)))
                continue
            except Exception:  # noqa: BLE001
                pass
        if index + 1 < count:
            points.append((nx, ny))
    return points


def entity_points(entity, explode_limit=100000):
    """
    实体 -> [(x,y)]（2D，忽略 z）。返回 (points, kind, closed, linetype)
    """
    kind = entity.dxftype()
    layer = str(getattr(entity.dxf, 'layer', '') or '')
    linetype = str(getattr(entity.dxf, 'linetype', '') or '')
    points = []
    closed = False
    try:
        if kind == 'LINE':
            start, end = entity.dxf.start, entity.dxf.end
            points = [(float(start[0]), float(start[1])), (float(end[0]), float(end[1]))]
        elif kind == 'LWPOLYLINE':
            closed = bool(entity.closed)
            points = polyline_points(list(entity.get_points('xyb')), closed)
        elif kind == 'POLYLINE':
            closed = bool(entity.is_closed)
            points = polyline_points([
                (vertex.dxf.location.x, vertex.dxf.location.y, getattr(vertex.dxf, 'bulge', 0.0))
                for vertex in entity.vertices
            ], closed)
        elif kind == 'CIRCLE':
            center = entity.dxf.center
            radius = float(entity.dxf.radius)
            closed = True
            for index in range(25):
                angle = 2 * math.pi * index / 24
                points.append((center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle)))
        elif kind == 'ARC':
            center = entity.dxf.center
            radius = float(entity.dxf.radius)
            start = math.radians(float(entity.dxf.start_angle))
            end = math.radians(float(entity.dxf.end_angle))
            sweep = (end - start) % (2 * math.pi)
            samples = max(6, int(abs(sweep) / (math.pi / 12)) + 1)
            for index in range(samples + 1):
                angle = start + sweep * index / samples
                points.append((center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle)))
        elif kind == 'ELLIPSE':
            center = entity.dxf.center
            major = entity.dxf.major_axis
            ratio = float(entity.dxf.ratio)
            closed = True
            for index in range(33):
                angle = 2 * math.pi * index / 32
                points.append((center[0] + major[0] * math.cos(angle) - major[1] * ratio * math.sin(angle),
                               center[1] + major[1] * math.cos(angle) + major[0] * ratio * math.sin(angle)))
        elif kind == 'SPLINE':
            points = [(float(p[0]), float(p[1])) for p in entity.flattening(0.5, 400)]
            if len(points) > 2:
                closed = math.hypot(points[0][0] - points[-1][0], points[0][1] - points[-1][1]) < 0.5
        elif kind == 'LEADER':
            points = [(float(p[0]), float(p[1])) for p in entity.vertices]
    except Exception:  # noqa: BLE001
        return [], kind, False, linetype
    return points, kind, closed, linetype


def hatch_region(entity):
    """
    HATCH -> 外边界多边形（单位：图纸单位）
    """
    try:
        import ezdxf.path
        sub_paths = list(ezdxf.path.from_hatch(entity))
    except Exception:  # noqa: BLE001
        return None
    polygons = []
    for path in sub_paths:
        points = [(float(point[0]), float(point[1])) for point in path.flattening(0.2)]
        if len(points) >= 2 and math.hypot(points[0][0] - points[-1][0], points[0][1] - points[-1][1]) < 1e-6:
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

    outer = max(polygons, key=lambda p: abs(signed_area(p)))
    outer_area = abs(signed_area(outer))
    if outer_area <= 0:
        return None
    hole_area = sum(abs(signed_area(p)) for p in polygons if p is not outer)
    return {
        'points': outer,
        'area': max(outer_area - hole_area, 0.0),
        'perimeter': sum(math.hypot(x2 - x1, y2 - y1)
                         for (x1, y1), (x2, y2) in zip(outer, outer[1:] + outer[:1])),
        'pattern': str(getattr(entity.dxf, 'pattern_name', '') or ''),
        'layer': str(getattr(entity.dxf, 'layer', '') or ''),
    }


def scan_doc(doc, warnings, keep_splines=False):
    """
    扫描模型空间：几何/圆/弧/文字/尺寸/填充。返回原始（图纸单位）记录
    """
    msp = doc.modelspace()
    geometry = []       # 线段型几何
    arcs = []           # 原生 ARC
    circles = []        # 原生 CIRCLE
    texts = []          # 文字
    dimensions = []     # DIMENSION 实体
    hatches = []        # HATCH 面域
    block_attributes = []
    layer_counts = {}
    entity_counts = {}
    insert_count = 0
    exploded = 0
    spline_skipped = [0]

    def add_text(text, x, y, layer, source='text', height=None):
        text = plain_text(text)
        if text:
            texts.append({'text': text, 'x': float(x), 'y': float(y), 'layer': layer,
                          'source': source, 'height': height})

    def add_geometry(points, kind, closed, linetype, layer):
        if len(points) < 2:
            return
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        geometry.append({
            'kind': kind, 'layer': layer, 'linetype': linetype, 'closed': bool(closed),
            'points': [(float(p[0]), float(p[1])) for p in points],
            'box': (min(xs), min(ys), max(xs), max(ys)),
        })

    for entity in msp:
        kind = entity.dxftype()
        layer = str(getattr(entity.dxf, 'layer', '') or '')
        entity_counts[kind] = entity_counts.get(kind, 0) + 1
        layer_counts[layer] = layer_counts.get(layer, 0) + 1
        try:
            if kind == 'HATCH':
                region = hatch_region(entity)
                if region:
                    hatches.append(region)
                continue
            if kind == 'INSERT':
                insert_count += 1
                for attribute in getattr(entity, 'attribs', []):
                    try:
                        add_text(attribute.dxf.text, attribute.dxf.insert[0], attribute.dxf.insert[1],
                                 getattr(attribute.dxf, 'layer', layer), source='attrib')
                        block_attributes.append({'tag': plain_text(attribute.dxf.tag),
                                                 'value': plain_text(attribute.dxf.text)})
                    except Exception:  # noqa: BLE001
                        pass
                # 块内真实几何（非标题栏块）展开：块尺寸小于页面 60% 时才展开
                try:
                    block = doc.blocks.get(entity.dxf.name)
                    if block is not None:
                        block_points = []
                        for virtual in entity.virtual_entities():
                            if virtual.dxftype() in ('TEXT', 'MTEXT', 'ATTDEF', 'ATTRIB'):
                                try:
                                    raw = virtual.plain_text() if virtual.dxftype() == 'MTEXT' else virtual.dxf.text
                                    position = virtual.dxf.insert
                                    add_text(raw, position[0], position[1], getattr(virtual.dxf, 'layer', layer),
                                             source='block-text')
                                except Exception:  # noqa: BLE001
                                    pass
                                continue
                            points, vkind, vclosed, vlinetype = entity_points(virtual)
                            if points:
                                xs = [p[0] for p in points]
                                ys = [p[1] for p in points]
                                block_points.append((min(xs), min(ys), max(xs), max(ys), vkind, vclosed, vlinetype, points))
                        if block_points:
                            bw = max(p[2] for p in block_points) - min(p[0] for p in block_points)
                            bh = max(p[3] for p in block_points) - min(p[1] for p in block_points)
                            ext = doc.header.get('$EXTMAX') or (0, 0, 0)
                            page_span = max(abs(float(ext[0])), 1.0)
                            if max(bw, bh) < page_span * 0.6:
                                for item in block_points:
                                    add_geometry(item[7], 'BLOCK-' + item[4], item[5], item[6], layer)
                                exploded += 1
                except Exception:  # noqa: BLE001
                    pass
                continue
            if kind in ('TEXT', 'MTEXT', 'ATTRIB', 'ATTDEF'):
                try:
                    raw = entity.plain_text() if kind == 'MTEXT' and hasattr(entity, 'plain_text') else entity.dxf.text
                    position = entity.dxf.insert
                    height = getattr(entity.dxf, 'height', None) or getattr(entity.dxf, 'char_height', None)
                    add_text(raw, position[0], position[1], layer,
                             source='mtext' if kind == 'MTEXT' else 'text', height=height)
                except Exception:  # noqa: BLE001
                    pass
                continue
            if kind == 'DIMENSION':
                try:
                    measurement = float(entity.get_measurement())
                except Exception:  # noqa: BLE001
                    measurement = None
                defpoint = entity.dxf.defpoint
                p2 = getattr(entity.dxf, 'defpoint2', None)
                p3 = getattr(entity.dxf, 'defpoint3', None)
                distance = None
                if p2 is not None and p3 is not None:
                    distance = math.hypot(p3[0] - p2[0], p3[1] - p2[1])
                base_type = int(getattr(entity.dxf, 'dimtype', 0)) & 7
                dim_text = ''
                try:
                    dim_text = plain_text(getattr(entity.dxf, 'text', '') or '')
                    if dim_text in ('<>', ''):
                        dim_text = ''
                except Exception:  # noqa: BLE001
                    dim_text = ''
                dimensions.append({
                    'measurement': measurement, 'distance': distance,
                    'x': float(defpoint[0]), 'y': float(defpoint[1]),
                    'defpoints': [[float(p[0]), float(p[1])] for p in (defpoint, p2, p3) if p is not None],
                    'dimtype': base_type, 'text': dim_text, 'layer': layer,
                })
                continue
            if kind == 'CIRCLE':
                try:
                    center = entity.dxf.center
                    radius = float(entity.dxf.radius)
                    circles.append({'x': float(center[0]), 'y': float(center[1]),
                                    'r': radius, 'layer': layer, 'source': 'native'})
                    ring = [(float(center[0]) + radius * math.cos(2 * math.pi * index / 24),
                             float(center[1]) + radius * math.sin(2 * math.pi * index / 24)) for index in range(25)]
                    geometry.append({'kind': 'CIRCLE', 'layer': layer, 'linetype': linetype, 'closed': True,
                                     'points': ring, 'box': (center[0] - radius, center[1] - radius,
                                                             center[0] + radius, center[1] + radius),
                                     'separate': True})
                except Exception:  # noqa: BLE001
                    pass
                continue
            if kind == 'ARC':
                try:
                    center = entity.dxf.center
                    radius = float(entity.dxf.radius)
                    a0 = float(entity.dxf.start_angle) % 360.0
                    a1 = float(entity.dxf.end_angle) % 360.0
                    arcs.append({'cx': float(center[0]), 'cy': float(center[1]), 'r': radius,
                                 'a0': a0, 'a1': a1, 'layer': layer})
                    sweep = (a1 - a0) % 360.0 or 360.0
                    steps = max(4, int(sweep / 20.0) + 1)
                    points = [(center[0] + radius * math.cos(math.radians(a0 + sweep * index / steps)),
                               center[1] + radius * math.sin(math.radians(a0 + sweep * index / steps)))
                              for index in range(steps + 1)]
                    xs = [p[0] for p in points]
                    ys = [p[1] for p in points]
                    geometry.append({'kind': 'ARC', 'layer': layer, 'linetype': linetype, 'closed': False,
                                     'points': points, 'box': (min(xs), min(ys), max(xs), max(ys)),
                                     'separate': True})
                except Exception:  # noqa: BLE001
                    pass
                continue
            if kind == 'SPLINE' and not keep_splines:
                spline_skipped[0] += 1
                continue
            points, kind2, closed, linetype = entity_points(entity)
            add_geometry(points, kind2, closed, linetype, layer)
        except Exception as error:  # noqa: BLE001
            warnings.append('实体 %s 解析失败：%s' % (kind, str(error)[:120]))
    if spline_skipped[0]:
        warnings.append('跳过 %d 个 SPLINE 实体（多为文字轮廓；--keep-splines 可保留）' % spline_skipped[0])
    return {
        'geometry': geometry, 'arcs': arcs, 'circles': circles, 'texts': texts,
        'dimensions': dimensions, 'hatches': hatches, 'blockAttributes': block_attributes,
        'layerCounts': layer_counts, 'entityCounts': entity_counts,
        'insertCount': insert_count, 'explodedInsertCount': exploded,
        'msp': msp,
    }


# 单位/比例


def calibrate(doc, raw, warnings):
    units = doc.header.get('$INSUNITS')
    unit_to_mm = UNIT_TO_MM.get(units) if units is not None else None
    if unit_to_mm is None:
        unit_to_mm = 1.0
        if units is None:
            warnings.append('DXF 未声明 $INSUNITS，按图纸单位=mm 处理（请核对比例）')
        else:
            warnings.append('未知 $INSUNITS=%s，按图纸单位=mm 处理' % units)
    ratios = []
    samples = []
    for dim in raw['dimensions']:
        measurement = dim.get('measurement')
        distance = dim.get('distance')
        if measurement and distance and measurement > 0 and distance > 0.5:
            ratio = measurement / distance
            if 0.01 <= ratio <= 200:
                ratios.append(ratio)
                samples.append(round(ratio, 4))
    ratios.sort()
    scale_ratio = ratios[len(ratios) // 2] if ratios else 1.0
    source = 'dimensions' if len(ratios) >= 2 else 'units'
    drawing_scale = None
    if len(ratios) < 2:
        # 标题栏比例文字（1:1 / 2:1 / 1:2）
        for item in raw['texts']:
            match = re.search(r'(?<!\d)(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)(?!\d)', item.get('text') or '')
            if match:
                try:
                    numerator = float(match.group(1))
                    denominator = float(match.group(2))
                    if numerator > 0 and denominator > 0:
                        scale_ratio = denominator / numerator
                        drawing_scale = '%g:%g' % (numerator, denominator)
                        source = 'title'
                        break
                except ValueError:
                    continue
    if source == 'dimensions' and abs(scale_ratio - 1.0) < 0.02:
        source = 'units'
    if source == 'dimensions':
        warnings.append('按 DIMENSION 测量值反推绘图比例 %.4f（%d 个样本）' % (scale_ratio, len(ratios)))
    factor = float(unit_to_mm) * float(scale_ratio)
    if abs(factor - 1.0) < 1e-9:
        confidence = 'high' if units == 4 else 'medium'
    else:
        confidence = 'high' if len(ratios) >= 2 else 'medium'
    calibration = {
        'mmPerUnit': round(factor, 6),
        'source': source if source != 'title' else 'title',
        'samples': len(ratios),
        'confidence': confidence,
        'drawingScale': drawing_scale,
        'ratios': samples[:20],
    }
    return calibration, factor


# 图框/标题栏


def detect_frame(raw, factor, warnings):
    """
    返回 (frame_box, title_box)（图纸单位）。frame_box 用于剔除图框线
    """
    geometry = raw['geometry']
    if not geometry:
        return None, None
    span_x = max(item['box'][2] for item in geometry) - min(item['box'][0] for item in geometry)
    span_y = max(item['box'][3] for item in geometry) - min(item['box'][1] for item in geometry)
    if span_x <= 0 or span_y <= 0:
        return None, None
    pad = max(max(span_x, span_y) * 0.004, 0.5)
    horizontals = []
    verticals = []
    for item in geometry:
        x0, y0, x1, y1 = item['box']
        width = x1 - x0
        height = y1 - y0
        if height < pad * 2 and width > span_x * 0.55:
            horizontals.append(item['box'])
        elif width < pad * 2 and height > span_y * 0.55:
            verticals.append(item['box'])
    if len(horizontals) < 2 or len(verticals) < 2:
        return None, None
    frame = [
        min(box[0] for box in horizontals + verticals),
        min(box[1] for box in horizontals + verticals),
        max(box[2] for box in horizontals + verticals),
        max(box[3] for box in horizontals + verticals),
    ]
    frame_w = frame[2] - frame[0]
    frame_h = frame[3] - frame[1]
    if frame_w < span_x * 0.55 or frame_h < span_y * 0.55:
        return None, None
    title_threshold_x = frame[0] + frame_w * 0.55
    title_threshold_y = frame[1] + frame_h * 0.25
    title_texts = [item for item in raw['texts']
                   if title_threshold_x <= item['x'] <= frame[2] and frame[1] <= item['y'] <= title_threshold_y]
    if len(title_texts) < 2:
        warnings.append('检测到疑似图框矩形 %.1f×%.1f，但右下角无标题栏文字，未按图框剔除'
                        % (frame_w * factor, frame_h * factor))
        return None, None
    title_box = [title_threshold_x, frame[1], frame[2], title_threshold_y]
    warnings.append('已识别图框 %.1f×%.1f mm（剔除图框线/标题栏文字参与视图聚类的几何）'
                    % (frame_w * factor, frame_h * factor))
    return frame, title_box


def is_frame_layer(layer):
    upper = str(layer or '').upper()
    return any(name.upper() in upper for name in FRAME_LAYER_NAMES)


def is_center_entity(item):
    upper = str(item.get('layer') or '').upper()
    linetype = str(item.get('linetype') or '').upper()
    if any(name.upper() in upper for name in CENTER_LAYER_NAMES):
        return True
    return 'CENTER' in linetype or 'DASHDOT' in linetype


def is_dim_layer(layer):
    upper = str(layer or '').upper()
    return any(name.upper() in upper for name in DIM_LAYER_NAMES)


# 视图聚类


def union_find_views(items, pad):
    parent = list(range(len(items)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(len(items)):
        ax0, ay0, ax1, ay1 = items[i]['box']
        for j in range(i + 1, len(items)):
            bx0, by0, bx1, by1 = items[j]['box']
            if ax0 - pad <= bx1 and bx0 <= ax1 + pad and ay0 - pad <= by1 and by0 <= ay1 + pad:
                root_i, root_j = find(i), find(j)
                if root_i != root_j:
                    parent[root_j] = root_i
    groups = {}
    for index in range(len(items)):
        groups.setdefault(find(index), []).append(index)
    return list(groups.values())


def cluster_views(raw, factor, frame, title_box, warnings):
    geometry = raw['geometry']
    excluded_from_geometry = list(frame) if frame else None
    active = []
    frame_pad = None
    if frame:
        frame_pad = max((frame[2] - frame[0]) * 0.002, 0.5)
    for index, item in enumerate(geometry):
        if is_frame_layer(item['layer']):
            continue
        if title_box:
            cx = (item['box'][0] + item['box'][2]) / 2.0
            cy = (item['box'][1] + item['box'][3]) / 2.0
            if title_box[0] <= cx <= title_box[2] and title_box[1] <= cy <= title_box[3]:
                continue
        if frame:
            on_frame = (abs(item['box'][0] - frame[0]) < frame_pad or abs(item['box'][2] - frame[2]) < frame_pad
                        or abs(item['box'][1] - frame[1]) < frame_pad or abs(item['box'][3] - frame[3]) < frame_pad)
            x0, y0, x1, y1 = item['box']
            if on_frame and (x1 - x0 > (frame[2] - frame[0]) * 0.5 or y1 - y0 > (frame[3] - frame[1]) * 0.5):
                continue
        active.append(index)
    if len(active) < 4:
        active = list(range(len(geometry)))
        warnings.append('图框/标题栏过滤后几何过少，回退全部实体')
    active_items = [geometry[index] for index in active]
    if not active_items:
        return []
    gx0 = min(item['box'][0] for item in active_items)
    gy0 = min(item['box'][1] for item in active_items)
    gx1 = max(item['box'][2] for item in active_items)
    gy1 = max(item['box'][3] for item in active_items)
    span = max(gx1 - gx0, gy1 - gy0, 1e-6)
    pad = max(span * 0.006, 0.5)
    groups = union_find_views(active_items, pad)
    clusters = []
    for indices in groups:
        items = [active_items[index] for index in indices]
        x0 = min(item['box'][0] for item in items)
        y0 = min(item['box'][1] for item in items)
        x1 = max(item['box'][2] for item in items)
        y1 = max(item['box'][3] for item in items)
        if (x1 - x0) < span * 0.015 and (y1 - y0) < span * 0.015:
            continue
        if len(items) < 2:
            continue
        clusters.append({'items': items, 'box': [x0, y0, x1, y1]})
    # 文字轮廓（SPLINE 描边）剔除：spline 占比高且无圆/弧的簇
    result = []
    for cluster in clusters:
        kinds = {}
        for item in cluster['items']:
            key = item['kind']
            kinds[key] = kinds.get(key, 0) + 1
        spline_like = sum(count for key, count in kinds.items()
                          if 'SPLINE' in key)
        total = len(cluster['items'])
        local_circles = 0
        for circle in raw['circles']:
            if (cluster['box'][0] - 2 <= circle['x'] <= cluster['box'][2] + 2
                    and cluster['box'][1] - 2 <= circle['y'] <= cluster['box'][3] + 2):
                local_circles += 1
        if spline_like >= max(3, total * 0.5) and local_circles == 0:
            warnings.append('剔除文字轮廓簇（SPLINE %d/%d，%.1f×%.1f mm）'
                            % (spline_like, total, (cluster['box'][2] - cluster['box'][0]) * factor,
                               (cluster['box'][3] - cluster['box'][1]) * factor))
            continue
        result.append(cluster)
    # 小簇若整体落在某个大簇包围盒内（如 HLR 出的圆孔轮廓、孤立小特征），并入大簇，避免拆成独立视图
    result.sort(key=lambda cluster: -((cluster['box'][2] - cluster['box'][0]) * (cluster['box'][3] - cluster['box'][1])))
    merged = []
    for cluster in result:
        area = (cluster['box'][2] - cluster['box'][0]) * (cluster['box'][3] - cluster['box'][1])
        target = None
        for host in merged:
            host_area = (host['box'][2] - host['box'][0]) * (host['box'][3] - host['box'][1])
            if area > host_area * 0.5:
                continue
            if (cluster['box'][0] >= host['box'][0] - 1 and cluster['box'][2] <= host['box'][2] + 1
                    and cluster['box'][1] >= host['box'][1] - 1 and cluster['box'][3] <= host['box'][3] + 1):
                target = host
                break
        if target is None:
            merged.append(cluster)
        else:
            target['items'].extend(cluster['items'])
            target['box'] = [min(target['box'][0], cluster['box'][0]),
                             min(target['box'][1], cluster['box'][1]),
                             max(target['box'][2], cluster['box'][2]),
                             max(target['box'][3], cluster['box'][3])]
    result = merged
    # 阅读顺序：先上后下、先左后右
    result.sort(key=lambda cluster: (-round(cluster['box'][3], 1), round(cluster['box'][0], 1)))
    for order, cluster in enumerate(result, start=1):
        cluster['order'] = order
    return result


# 轮廓闭合修复 / 环


def point_key(x, y, tol):
    return (int(round(x / tol)), int(round(y / tol)))


def trace_loops(segments, arcs, tol):
    """
    线段+圆弧 -> 闭合环。返回 (loops, open_edge_count, max_open_gap)
    """
    if len(segments) + len(arcs) > 20000:
        stride = max(1, (len(segments) + len(arcs)) // 20000)
        segments = segments[::stride]
    edges = []  # {'points': [(x,y)...], 'a': key, 'b': key, 'used': False}

    def add_edge(points):
        if len(points) < 2:
            return None
        ax, ay = points[0]
        bx, by = points[-1]
        if math.hypot(bx - ax, by - ay) < 1e-9 and len(points) > 2:
            bx, by = points[-2]
        return {'points': [(float(x), float(y)) for x, y in points],
                'a': point_key(ax, ay, tol), 'b': point_key(bx, by, tol), 'used': False,
                'a_pt': (ax, ay), 'b_pt': (bx, by)}

    for segment in segments:
        edge = add_edge([(segment[0], segment[1]), (segment[2], segment[3])])
        if edge:
            edges.append(edge)
    for arc in arcs:
        points = []
        sweep = (arc['a1'] - arc['a0']) % 360.0
        if sweep <= 1e-9:
            sweep = 360.0
        steps = max(3, int(sweep / 20.0) + 1)
        for index in range(steps + 1):
            angle = math.radians(arc['a0'] + sweep * index / steps)
            points.append((arc['cx'] + arc['r'] * math.cos(angle), arc['cy'] + arc['r'] * math.sin(angle)))
        edge = add_edge(points)
        if edge:
            edges.append(edge)
    adjacency = {}
    for index, edge in enumerate(edges):
        adjacency.setdefault(edge['a'], []).append(index)
        adjacency.setdefault(edge['b'], []).append(index)
    loops = []
    open_edges = 0
    max_gap = 0.0
    for start_index in range(len(edges)):
        if edges[start_index]['used']:
            continue
        start_edge = edges[start_index]
        chain_points = list(start_edge['points'])
        start_edge['used'] = True
        current_key = start_edge['b']
        start_key = start_edge['a']
        guard = 0
        closed = False
        max_guard = len(edges) + 2
        while guard < len(edges) + 2:
            guard += 1
            if current_key == start_key:
                closed = True
                break
            candidates = [index for index in adjacency.get(current_key, []) if not edges[index]['used']]
            if not candidates:
                break
            if len(candidates) > 1:
                # 选与当前方向最接近的边（继续走直线/圆弧，避免在交叉处乱拐）
                px, py = chain_points[-1]
                qx, qy = chain_points[max(0, len(chain_points) - 2)]
                direction = (px - qx, py - qy)
                norm = math.hypot(*direction) or 1.0
                direction = (direction[0] / norm, direction[1] / norm)

                def score(index):
                    edge = edges[index]
                    if edge['a'] == current_key:
                        target = edge['points'][min(3, len(edge['points']) - 1)]
                    else:
                        target = edge['points'][max(0, len(edge['points']) - 4)]
                    vx, vy = target[0] - px, target[1] - py
                    length = math.hypot(vx, vy) or 1.0
                    return -(direction[0] * vx + direction[1] * vy) / length

                candidates.sort(key=score)
            next_index = candidates[0]
            next_edge = edges[next_index]
            next_edge['used'] = True
            if next_edge['a'] == current_key:
                chain_points.extend(next_edge['points'][1:])
                current_key = next_edge['b']
            else:
                chain_points.extend(list(reversed(next_edge['points']))[1:])
                current_key = next_edge['a']
        if closed and len(chain_points) >= 3:
            if math.hypot(chain_points[-1][0] - chain_points[0][0],
                          chain_points[-1][1] - chain_points[0][1]) > 1e-9:
                chain_points.append(chain_points[0])
            loops.append(chain_points)
        elif len(chain_points) >= 2:
            open_edges += 1
            max_gap = max(max_gap, math.hypot(chain_points[-1][0] - chain_points[0][0],
                                              chain_points[-1][1] - chain_points[0][1]))
    return loops, open_edges, max_gap


def build_loops(segments, arcs, circles, view_box, factor, warnings):
    """
    视图 -> 外轮廓/内环（Shapely 平面图 + 容差递进吸附）。

    与产品 drawing_dxf.py 的 edge-silhouette 相比，这里用 polygonize 处理 T 形接头
    （折弯截面里筋板与腹板共线、圆角与直线端点不重合等），失败时按容差 0.02→0.1→0.3→1.0 mm
    递进吸附；仍失败才用凸包/包围盒降级并标记 profileDegraded
    """
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import polygonize, unary_union
    try:
        from shapely import set_precision
    except Exception:  # noqa: BLE001
        set_precision = None
    width = view_box[2] - view_box[0]
    height = view_box[3] - view_box[1]
    bbox_area = max(width * height, 1e-9)

    def arc_lines(arcs_in):
        result = []
        for arc in arcs_in:
            sweep = (arc['a1'] - arc['a0']) % 360.0
            if sweep <= 1e-9:
                sweep = 360.0
            steps = max(6, int(sweep / 12.0) + 1)
            points = [(arc['cx'] + arc['r'] * math.cos(math.radians(arc['a0'] + sweep * index / steps)),
                       arc['cy'] + arc['r'] * math.sin(math.radians(arc['a0'] + sweep * index / steps)))
                      for index in range(steps + 1)]
            result.append(points)
        return result

    arc_polylines = arc_lines(arcs)
    diagnostics = {'toleranceMm': None, 'openEdges': 0, 'maxGapMm': 0.0, 'escalated': False,
                   'method': 'polygonize'}
    best = None
    for tolerance_mm in (0.0, 0.02, 0.1, 0.3, 1.0, 2.5):
        lines = []
        for segment in segments:
            if math.hypot(segment[2] - segment[0], segment[3] - segment[1]) > 1e-9:
                lines.append(LineString([(segment[0], segment[1]), (segment[2], segment[3])]))
        for polyline in arc_polylines:
            for a, b in zip(polyline, polyline[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-9:
                    lines.append(LineString([(a[0], a[1]), (b[0], b[1])]))
        if not lines:
            best = (None, [], diagnostics)
            break
        if tolerance_mm > 0 and set_precision is not None:
            grid = tolerance_mm / max(factor, 1e-9)
            lines = [set_precision(line, grid_size=grid) for line in lines]
            lines = [line for line in lines if not line.is_empty]
        merged = unary_union(lines)
        polygon_list = [poly for poly in polygonize(merged) if poly.area > 1e-9]
        diagnostics = {
            'toleranceMm': round(tolerance_mm, 3),
            'openEdges': 0,
            'maxGapMm': 0.0,
            'escalated': tolerance_mm > 0.0,
            'method': 'polygonize',
        }
        if polygon_list:
            best = (merged, polygon_list, diagnostics)
            if tolerance_mm == 0.0 or True:
                # 首个能生成面的容差即采用（确定性）
                break
        best = (merged, polygon_list, diagnostics)
    merged, line_polys, diagnostics = best if best else (None, [], diagnostics)

    loops = []
    outer_polygon = None
    degraded = False
    islands = []
    if line_polys:
        union = unary_union(line_polys)
        candidates = list(union.geoms) if union.geom_type == 'MultiPolygon' else [union]
        candidates = [poly for poly in candidates if poly.geom_type == 'Polygon' and poly.area > 1e-9]
        candidates.sort(key=lambda poly: poly.area, reverse=True)

        def coverage(poly):
            x0, y0, x1, y1 = poly.bounds
            return ((x1 - x0) / max(width, 1e-9)) * ((y1 - y0) / max(height, 1e-9))

        covering = [poly for poly in candidates if coverage(poly) >= 0.60]
        if covering:
            outer_polygon = max(covering, key=lambda poly: poly.area)
        elif candidates:
            outer_polygon = candidates[0]
            degraded = True
        # 其余多边形：在外部 -> 独立区域；在内部且小 -> 内孔
        for poly in candidates:
            if outer_polygon is not None and poly is outer_polygon:
                continue
            if outer_polygon is not None and outer_polygon.contains(poly.representative_point()):
                if poly.area < outer_polygon.area * 0.6:
                    loops.append({'points': ring_points(poly.exterior.coords, factor),
                                  'kind': 'inner', 'closed': True,
                                  'areaMm2': round(poly.area * factor * factor, 3), 'source': 'edges'})
                    for interior in poly.interiors:
                        loops.append({'points': ring_points(interior.coords, factor),
                                      'kind': 'inner', 'closed': True,
                                      'areaMm2': 0.0, 'source': 'edges'})
                continue
            islands.append(poly)
    # 外轮廓及其内环
    if outer_polygon is not None:
        loops.insert(0, {'points': ring_points(outer_polygon.exterior.coords, factor),
                         'kind': 'outer', 'closed': True,
                         'areaMm2': round(outer_polygon.area * factor * factor, 3),
                         'source': 'edges'})
        for interior in outer_polygon.interiors:
            ring = ring_points(interior.coords, factor)
            loops.append({'points': ring, 'kind': 'inner', 'closed': True,
                          'areaMm2': round(abs(areaValue(ring)) * factor * factor, 3), 'source': 'edges'})
    for poly in islands:
        loops.append({'points': ring_points(poly.exterior.coords, factor),
                      'kind': 'outer', 'closed': True,
                      'areaMm2': round(poly.area * factor * factor, 3),
                      'source': 'edges', 'island': True})
    # 圆：外圆或内孔
    outer_for_test = None
    outer_loops = [loop for loop in loops if loop['kind'] == 'outer']
    if outer_loops:
        try:
            outer_for_test = Polygon(outer_loops[0]['points'])
            if not outer_for_test.is_valid:
                outer_for_test = outer_for_test.buffer(0)
        except Exception:  # noqa: BLE001
            outer_for_test = None
    for circle in circles:
        cx, cy, radius = float(circle['cx']), float(circle['cy']), float(circle['r'])
        area = math.pi * radius * radius
        is_outer_circle = (outer_polygon is None and area >= bbox_area * 0.35
                           and radius * 2.0 >= min(width, height) * 0.7)
        points = circle_ring(cx, cy, radius)
        if is_outer_circle:
            loops.insert(0, {'points': points, 'kind': 'outer', 'closed': True,
                             'areaMm2': round(area * factor * factor, 3), 'source': 'circle',
                             'circle': {'cx': cx, 'cy': cy, 'r': radius}})
            outer_for_test = Polygon(points)
            diagnostics['source'] = 'circle'
            continue
        if outer_for_test is not None:
            try:
                inside = outer_for_test.contains(Point(cx, cy))
            except Exception:  # noqa: BLE001
                inside = point_in_polygon(cx, cy, outer_loops[0]['points'])
            if inside:
                loops.append({'points': points, 'kind': 'inner', 'closed': True,
                              'areaMm2': round(area * factor * factor, 3), 'source': 'circle',
                              'circle': {'cx': cx, 'cy': cy, 'r': radius}})
            # 外部圆在不规则视图里可能是其它区域的轮廓，忽略（放进 warnings 由角色判断）
    if not outer_loops:
        # 兜底：所有线段点的凸包（degraded），保证重建至少有轮廓
        points = []
        for segment in segments:
            points.append([segment[0], segment[1]])
            points.append([segment[2], segment[3]])
        for circle in circles:
            points.append([circle['cx'] - circle['r'], circle['cy'] - circle['r']])
            points.append([circle['cx'] + circle['r'], circle['cy'] + circle['r']])
        if len(points) >= 3:
            from shapely.geometry import MultiPoint
            hull = MultiPoint(points).convex_hull
            if hull.geom_type == 'Polygon' and hull.area > 1e-9:
                loops.append({'points': ring_points(hull.exterior.coords, factor),
                              'kind': 'outer', 'closed': True,
                              'areaMm2': round(hull.area * factor * factor, 3),
                              'source': 'convex-hull-degraded'})
                degraded = True
    diagnostics['degraded'] = degraded
    if degraded and warnings is not None:
        warnings.append('轮廓闭合降级：%s（容差 %.2f mm，线宽 %.3f mm 吸附）'
                        % ('凸包/最大面' if not outer_polygon else '最大面未覆盖包围盒 60%',
                           diagnostics['toleranceMm'] or 0.0,
                           (diagnostics['toleranceMm'] or 0.0)))
    return loops, diagnostics


def ring_points(coords, factor):
    points = []
    for coord in coords:
        x = float(coord[0])
        y = float(coord[1])
        if points and math.hypot(x - points[-1][0], y - points[-1][1]) < 1e-9:
            continue
        points.append([x, y])
    if len(points) >= 2 and math.hypot(points[0][0] - points[-1][0], points[0][1] - points[-1][1]) < 1e-9:
        points = points[:-1]
    if len(points) > 2000:
        stride = max(1, len(points) // 2000)
        points = points[::stride]
    return simplify(points, 0.01 / max(factor, 1e-9))


def circle_ring(cx, cy, radius, samples=72):
    points = []
    for index in range(samples):
        angle = 2.0 * math.pi * index / samples
        points.append([cx + radius * math.cos(angle), cy + radius * math.sin(angle)])
    return points


def contour_net_area(loops):
    total = 0.0
    for loop in loops:
        area = 0.0
        points = loop['points']
        for index in range(len(points)):
            x1, y1 = points[index]
            x2, y2 = points[(index + 1) % len(points)]
            area += x1 * y2 - x2 * y1
        area = abs(area) / 2.0
        total += area if loop['kind'] == 'outer' else -area
    return total


def areaValue(points):
    total = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        total += x1 * y2 - x2 * y1
    return total / 2.0


def bboxValue(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def simplify(points, tolerance):
    if tolerance <= 0 or len(points) < 4:
        return [[float(p[0]), float(p[1])] for p in points]
    if len(points) > 4000:
        stride = max(1, len(points) // 4000)
        points = list(points[::stride]) + ([points[-1]] if (len(points) - 1) % stride else [])
        if len(points) < 4:
            return [[float(p[0]), float(p[1])] for p in points]
    try:
        from core_utils import simplify_polygon
        result = simplify_polygon([[float(p[0]), float(p[1])] for p in points], tolerance)
        if len(result) >= 3:
            return result
    except Exception:  # noqa: BLE001
        pass
    return [[float(p[0]), float(p[1])] for p in points]


def point_in_polygon(x, y, polygon):
    inside = False
    count = len(polygon)
    for index in range(count):
        x1, y1 = polygon[index]
        x2, y2 = polygon[(index + 1) % count]
        if (y1 > y) != (y2 > y):
            xin = (x2 - x1) * (y - y1) / (y2 - y1 + 1e-30) + x1
            if x < xin:
                inside = not inside
    return inside


# 尺寸文字解析

DIAMETER_PATTERN = re.compile(r'(?:Ø|Φ|φ|∅|DIA\.?\s*|%%[cC]\s*|(?<![A-Za-z])D\s*)(\d+(?:\.\d+)?)', re.IGNORECASE)
RADIUS_PATTERN = re.compile(r'(?<![A-Za-z0-9])R\s*(\d+(?:\.\d+)?)\b', re.IGNORECASE)
THICKNESS_PATTERN = re.compile(r'(?:板厚|厚|THK|THICK(?:NESS)?|[tT]\s*=)\s*[:：]?\s*(\d+(?:\.\d+)?)', re.IGNORECASE)
THICKNESS_T_PATTERN = re.compile(r'(?<![A-Za-z0-9])(?:[tT]|厚)\s*(\d+(?:\.\d+)?)(?:\s*(?:mm|MM|))')
THREAD_PATTERN = re.compile(r'(?<![A-Za-z0-9])(M\d+(?:\.\d+)?)(?:\s*[x×]\s*(\d+(?:\.\d+)?))?')
ANGLE_PATTERN = re.compile(r'(\d+(?:\.\d+)?)\s*°')
COUNT_DIAMETER_PATTERN = re.compile(r'(\d+)\s*[-×xX*]\s*(?:Ø|Φ|φ|∅|%%[cC])\s*(\d+(?:\.\d+)?)', re.IGNORECASE)
LINEAR_PATTERN = re.compile(r'(?<![A-Za-z0-9.ØΦφ∅])(\d+(?:\.\d+)?)(?![0-9.])')
TOLERANCE_SUFFIX = re.compile(r'^\s*(?:±\s*\d+(?:\.\d+)?|\(\s*[+-]?\d+(?:\.\d+)?\s*[,，]\s*[+-]?\d+(?:\.\d+)?\s*\))')


def parse_text_dimensions(text, x, y, confidence_base=0.7):
    """
    解析单条文字里的尺寸。返回 dim 列表
    """
    result = []
    raw = str(text or '').strip()
    if not raw:
        return result
    if re.match(r'^\s*\d+(?:\.\d+)?\s*:\s*\d+(?:\.\d+)?\s*$', raw):
        return result  # 比例文字
    if re.match(r'^\s*(?:20\d\d|19\d\d)[/-]', raw):
        return result  # 日期
    if re.match(r'^\s*R\d+\s*$', raw) and not re.match(r'^\s*R\d+(?:\.\d+)?\s*$', raw):
        pass
    count_matches = COUNT_DIAMETER_PATTERN.findall(raw)
    for count, value in count_matches:
        result.append({'kind': 'diameter', 'text': raw, 'valueMm': float(value), 'unit': 'mm',
                       'position': [round(float(x), 2), round(float(y), 2)],
                       'count': int(count), 'confidence': round(confidence_base + 0.15, 3)})
    cleaned = COUNT_DIAMETER_PATTERN.sub(' ', raw)
    for value in DIAMETER_PATTERN.findall(cleaned):
        try:
            number = float(value)
        except ValueError:
            continue
        result.append({'kind': 'diameter', 'text': raw, 'valueMm': number, 'unit': 'mm',
                       'position': [round(float(x), 2), round(float(y), 2)], 'confidence': confidence_base})
    for value in RADIUS_PATTERN.findall(cleaned):
        try:
            number = float(value)
        except ValueError:
            continue
        if any(abs(number - item['valueMm']) < 1e-6 for item in result):
            continue
        result.append({'kind': 'radius', 'text': raw, 'valueMm': number, 'unit': 'mm',
                       'position': [round(float(x), 2), round(float(y), 2)], 'confidence': confidence_base})
    thickness_matches = THICKNESS_PATTERN.findall(raw)
    for value in thickness_matches:
        try:
            result.append({'kind': 'thickness', 'text': raw, 'valueMm': float(value), 'unit': 'mm',
                           'position': [round(float(x), 2), round(float(y), 2)], 'confidence': 0.9})
        except ValueError:
            continue
    for match in THREAD_PATTERN.finditer(raw):
        result.append({'kind': 'thread', 'text': match.group(1), 'valueMm': float(match.group(1)[1:]),
                       'unit': 'mm', 'position': [round(float(x), 2), round(float(y), 2)],
                       'confidence': 0.8})
    for value in ANGLE_PATTERN.findall(raw):
        result.append({'kind': 'angle', 'text': raw, 'valueMm': float(value), 'unit': 'deg',
                       'position': [round(float(x), 2), round(float(y), 2)], 'confidence': 0.8})
    if not result:
        # 纯数字/带公差：linear（含汉字/字母编号的备注一律不进尺寸，避免假阳性）
        plain = raw.strip()
        plain = re.sub(r'(?i)\s*mm\s*$', '', plain).strip()
        plain = TOLERANCE_SUFFIX.sub('', plain).strip()
        if re.match(r'^\d+(?:\.\d+)?$', plain):
            number = float(plain)
            if number > 0:
                result.append({'kind': 'linear', 'text': raw, 'valueMm': number, 'unit': 'mm',
                               'position': [round(float(x), 2), round(float(y), 2)],
                               'confidence': round(confidence_base - 0.1, 3)})
    return result


def parse_dimension_entities(dimensions, factor):
    result = []
    kind_map = {0: 'linear', 1: 'linear', 2: 'angle', 3: 'diameter', 4: 'radius', 5: 'angle', 6: 'linear'}
    for dim in dimensions:
        measurement = dim.get('measurement')
        if not measurement or measurement < 0.5:
            continue
        if int(dim.get('dimtype') or 0) >= 128:
            continue  # ordinate / 特殊标注，测量值不可信
        result.append({
            'kind': kind_map.get(dim.get('dimtype'), 'unknown'),
            'text': dim.get('text') or '',
            'valueMm': round(float(measurement) * factor, 4),
            'unit': 'mm',
            'position': [round(float(dim['x']) * factor, 2), round(float(dim['y']) * factor, 2)],
            'defpointsMm': [[round(float(point[0]) * factor, 2), round(float(point[1]) * factor, 2)]
                            for point in dim.get('defpoints') or []],
            'confidence': 0.9,
        })
    return result


# 视图构建


def build_view(cluster, order, raw, factor, frame, warnings):
    box = cluster['box']
    x0, y0, x1, y1 = box
    width = (x1 - x0) * factor
    height = (y1 - y0) * factor
    center_x = (x0 + x1) / 2.0
    center_y = (y0 + y1) / 2.0
    margin = max(4.0, max(width, height) * 0.03)
    diagnostics = {}

    def to_local(point):
        return [round((float(point[0]) - x0) * factor, 3), round((float(point[1]) - y0) * factor, 3)]

    centerlines = []
    segments = []
    segment_types = []
    view_arcs = []
    for item in cluster['items']:
        if is_center_entity(item):
            if item['points']:
                centerlines.append({'points': [to_local(point) for point in item['points']],
                                    'layer': item['layer'], 'linetype': item['linetype']})
            continue
        if item.get('separate'):
            continue
        points = item['points']
        layer_type = 'dimension' if is_dim_layer(item['layer']) else 'contour'
        if item['kind'] in ('LINE', 'BLOCK-LINE') or item['closed'] is False:
            local_points = [to_local(point) for point in points]
            for a, b in zip(local_points, local_points[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
                    segments.append([a[0], a[1], b[0], b[1]])
                    segment_types.append(layer_type)
        elif item['closed'] and len(points) >= 3:
            # 闭合多段线：既作为线段，也标记为候选环（由 trace_loops 闭合）
            local_points = [to_local(point) for point in points]
            for a, b in zip(local_points, local_points[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
                    segments.append([a[0], a[1], b[0], b[1]])
                    segment_types.append(layer_type)
            if math.hypot(local_points[-1][0] - local_points[0][0],
                          local_points[-1][1] - local_points[0][1]) > 1e-9:
                segments.append([local_points[-1][0], local_points[-1][1], local_points[0][0], local_points[0][1]])
                segment_types.append(layer_type)
        else:
            local_points = [to_local(point) for point in points]
            for a, b in zip(local_points, local_points[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
                    segments.append([a[0], a[1], b[0], b[1]])
                    segment_types.append(layer_type)
    # 去重线段（块展开可能重复），类型同步
    deduped = []
    deduped_types = []
    seen = set()
    for segment, segment_type in zip(segments, segment_types):
        key = tuple(round(value, 2) for value in segment)
        reverse = (key[2], key[3], key[0], key[1])
        if key in seen or reverse in seen:
            continue
        seen.add(key)
        deduped.append(segment)
        deduped_types.append(segment_type)
    segments = deduped
    segment_types = deduped_types
    # 弧（只保留落在视图内的）
    for arc in raw['arcs']:
        if not (x0 - margin / factor <= arc['cx'] <= x1 + margin / factor
                and y0 - margin / factor <= arc['cy'] <= y1 + margin / factor):
            continue
        view_arcs.append({
            'cx': round((arc['cx'] - x0) * factor, 3), 'cy': round((arc['cy'] - y0) * factor, 3),
            'r': round(arc['r'] * factor, 3), 'a0': round(arc['a0'], 3), 'a1': round(arc['a1'], 3),
            'confidence': 0.95,
        })
    # 圆（视图内 + 最近的视图）
    view_circles = []
    for circle in raw['circles']:
        cx = (circle['x'] - x0) * factor
        cy = (circle['y'] - y0) * factor
        if -margin <= cx <= width + margin and -margin <= cy <= height + margin:
            view_circles.append({
                'cx': round(cx, 3), 'cy': round(cy, 3),
                'r': round(circle['r'] * factor, 3),
                'source': 'native', 'confidence': 0.95, 'layer': circle['layer'],
            })
    # 环
    loops, loop_diag = build_loops(segments, view_arcs, view_circles, [0, 0, width, height], factor, warnings)
    diagnostics.update(loop_diag)
    # 圆 -> 孔/外圆角色
    outer_loop = next((loop for loop in loops if loop['kind'] == 'outer'), None)
    for circle in view_circles:
        circle['role'] = 'unknown'
        circle['confirmed'] = 'native'
        circle['diameterMm'] = round(circle['r'] * 2.0, 3)
        if outer_loop is not None:
            if point_in_polygon(circle['cx'], circle['cy'], outer_loop['points']):
                span = min(width, height)
                circle['role'] = 'hole' if circle['r'] * 2.0 < span * 0.6 else 'outer'
            else:
                circle['role'] = 'outside'
        # 已作为 loop 的圆标记
        for loop in loops:
            if loop.get('source') == 'circle':
                points = loop['points']
                lx = sum(p[0] for p in points) / len(points)
                ly = sum(p[1] for p in points) / len(points)
                if abs(lx - circle['cx']) < 0.05 and abs(ly - circle['cy']) < 0.05:
                    circle['role'] = 'hole' if loop['kind'] == 'inner' else circle['role']
    # 同心圆组：>1 时标记 counterbore 候选
    circles_sorted = sorted(view_circles, key=lambda item: -item['r'])
    for index, circle in enumerate(circles_sorted):
        for other in circles_sorted[index + 1:]:
            if abs(circle['cx'] - other['cx']) < 0.3 and abs(circle['cy'] - other['cy']) < 0.3:
                circle['concentric'] = other['r'] * 2.0
                other['concentricOuter'] = circle['r'] * 2.0
                if circle['role'] == 'hole':
                    other['role'] = 'hole'
                break
    # 文字：相对视图位置（页面 mm，保持绝对可映射）
    view_texts = []
    for text in raw['texts']:
        tx = (text['x'] - x0) * factor
        ty = (text['y'] - y0) * factor
        if -margin <= tx <= width + margin and -margin <= ty <= height + margin:
            view_texts.append({'text': text['text'], 'x': round(tx, 2), 'y': round(ty, 2),
                               'layer': text.get('layer', ''), 'source': text.get('source', ''),
                               'heightMm': round((text.get('height') or 0) * factor, 2)})
    # 尺寸文字解析（优先精确到视图）
    dimensions = []
    for item in view_texts:
        for dim in parse_text_dimensions(item['text'], item['x'], item['y']):
            dimensions.append(dim)
    for dim in parse_dimension_entities(raw['dimensions'], factor):
        dx = dim['position'][0] - x0 * factor
        dy = dim['position'][1] - y0 * factor
        if -margin * 2 <= dx <= width + margin * 2 and -margin * 2 <= dy <= height + margin * 2:
            dim['position'] = [round(dx, 2), round(dy, 2)]
            dim['defpointsMm'] = [[round(point[0] - x0 * factor, 2), round(point[1] - y0 * factor, 2)]
                                  for point in dim.get('defpointsMm') or []]
            dimensions.append(dim)
    # HATCH
    local_hatches = []
    for region in raw['hatches']:
        region_box = bboxValue(region['points'])
        if (region_box[0] >= x0 - 1 and region_box[1] >= y0 - 1
                and region_box[2] <= x1 + 1 and region_box[3] <= y1 + 1):
            local_hatches.append({
                'points': [to_local(point) for point in region['points']],
                'areaMm2': round(region['area'] * factor * factor, 3),
                'perimeterMm': round(region['perimeter'] * factor, 3),
                'meanWidthMm': round(2.0 * region['area'] / region['perimeter'] * factor, 3)
                if region['perimeter'] > 0 else None,
                'pattern': region['pattern'], 'layer': region['layer'],
            })
    hatch_area = sum(item['areaMm2'] for item in local_hatches)
    view_area = max(width * height, 1e-9)
    hatch_ratio = hatch_area / view_area
    # 45° 短对角线（剖面线）比例
    short_total = 0
    short_diagonal = 0
    for segment in segments:
        length = math.hypot(segment[2] - segment[0], segment[3] - segment[1])
        if length < 1e-6 or length >= 5.0:
            continue
        short_total += 1
        angle = math.degrees(math.atan2(segment[3] - segment[1], segment[2] - segment[0])) % 180.0
        if 20.0 < angle < 70.0 or 110.0 < angle < 160.0:
            short_diagonal += 1
    diagonal_ratio = short_diagonal / short_total if short_total else 0.0
    section_markers = [item['text'] for item in view_texts
                       if any(keyword in item['text'].upper() or keyword in item['text']
                              for keyword in ('SECTION', '剖视', '剖面', '局部放大', 'DETAIL'))]
    is_section = bool(section_markers) or hatch_ratio >= 0.05 or (diagonal_ratio >= 0.18 and short_total > 40)
    view_kind = 'section' if is_section else 'outline'
    return {
        'id': 'v%d' % order,
        'role': 'unknown',
        'roleConfidence': 0.0,
        'bboxMm': [0.0, 0.0, round(width, 3), round(height, 3)],
        'pageBoxMm': [round(x0 * factor, 3), round(y0 * factor, 3), round(x1 * factor, 3), round(y1 * factor, 3)],
        'segments': segments,
        'segmentTypes': segment_types,
        'arcs': view_arcs,
        'circles': view_circles,
        'loops': loops,
        'centerlines': centerlines,
        'texts': view_texts,
        'dimensions': dimensions,
        'hatch': {'score': round(hatch_ratio, 4), 'areaMm2': round(hatch_area, 3),
                  'regions': local_hatches[:6], 'diagonalRatio': round(diagonal_ratio, 4)},
        'viewKind': view_kind,
        'sectionMarkers': section_markers[:5],
        'openEdges': diagnostics.get('openEdges', 0),
        'maxGapMm': diagnostics.get('maxGapMm', 0.0),
        'closureToleranceMm': diagnostics.get('toleranceMm'),
        'contourAreaMm2': round(contour_net_area(loops), 3),
        'profileDegraded': bool(diagnostics.get('degraded')),
        'entityCount': len(cluster['items']),
        'warnings': [],
    }


# 标题栏


TITLE_TAG_MAP = {
    '零件名称': 'name', '产品名称': 'name', '名称': 'name', 'NAME': 'name',
    '零件图号': 'number', '图号': 'number', '物料编号': 'number', '图纸编号': 'number', 'DWGNO': 'number',
    '材料': 'material', 'MATERIAL': 'material', '材质': 'material',
    '重量': 'weightG', 'WEIGHT': 'weightG', '质量': 'weightG',
    '比例': 'scaleText', 'SCALE': 'scaleText',
    '绘图人': 'designer', '审核人': 'checker', '日期': 'date',
}


def extract_title(raw, source, warnings):
    title = {'name': '', 'drawingNumber': '', 'material': '', 'scaleText': '', 'weightG': None,
             'thicknessMm': None, 'revision': '', 'source': 'title-block'}
    for attribute in raw.get('blockAttributes') or []:
        tag = str(attribute.get('tag') or '').strip()
        value = str(attribute.get('value') or '').strip()
        if not value:
            continue
        for key, field in TITLE_TAG_MAP.items():
            if key.lower() in tag.lower():
                if field in ('weightG',):
                    match = re.search(r'(\d+(?:\.\d+)?)', value)
                    if match:
                        title['weightG'] = float(match.group(1))
                elif field == 'scaleText':
                    match = re.search(r'(?<!\d)(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)(?!\d)', value)
                    if match:
                        title['scaleText'] = '%s:%s' % (match.group(1), match.group(2))
                else:
                    target = 'drawingNumber' if field == 'number' else field
                    title[target] = value
                break
    if not title['name']:
        for item in raw['texts']:
            text = item['text']
            if re.search(r'[\u4e00-\u9fff]', text) and 2 <= len(text) <= 30 and '比例' not in text:
                title['name'] = text
                break
    material = title.get('material') or ''
    if material:
        match = re.search(r'(?<![A-Za-z0-9])[tT]\s*(\d+(?:\.\d+)?)', material)
        if match:
            title['thicknessMm'] = float(match.group(1))
    if not title['name']:
        stem = os.path.splitext(os.path.basename(source))[0]
        title['name'] = stem
        warnings.append('标题栏缺少零件名称，使用文件名')
    if not title['drawingNumber']:
        stem = os.path.splitext(os.path.basename(source))[0]
        candidates = re.findall(r'[A-Z]{1,6}\d[\w.\-/]{3,}|\d{3,}[A-Z][\w.\-/]{2,}|\d{6,}', stem.upper())
        candidates.sort(key=len, reverse=True)
        if candidates:
            title['drawingNumber'] = candidates[0]
            warnings.append('标题栏缺少图号，由文件名推断：' + candidates[0])
    return title


# 预览


def render_preview(ir, path):
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return None
    page = ir.get('page') or {}
    page_w = float(page.get('widthMm') or 420.0)
    page_h = float(page.get('heightMm') or 297.0)
    scale = min(2.0, 1800.0 / max(page_w, page_h))
    image = Image.new('RGB', (int(page_w * scale) + 20, int(page_h * scale) + 20), (255, 255, 255))
    draw = ImageDraw.Draw(image)

    def point(page_x, page_y):
        return (10 + page_x * scale, 10 + (page_h - page_y) * scale)

    for view in ir.get('views') or []:
        page_box = view.get('pageBoxMm') or [0, 0, 0, 0]
        ox, oy = float(page_box[0]), float(page_box[1])
        for segment in view.get('segments') or []:
            a = point(ox + segment[0], oy + segment[1])
            b = point(ox + segment[2], oy + segment[3])
            draw.line([a, b], fill=(60, 60, 60), width=1)
        for arc in view.get('arcs') or []:
            points = []
            sweep = (arc['a1'] - arc['a0']) % 360.0 or 360.0
            steps = max(4, int(sweep / 15.0))
            for index in range(steps + 1):
                angle = math.radians(arc['a0'] + sweep * index / steps)
                points.append(point(ox + arc['cx'] + arc['r'] * math.cos(angle),
                                    oy + arc['cy'] + arc['r'] * math.sin(angle)))
            for a, b in zip(points, points[1:]):
                draw.line([a, b], fill=(60, 60, 60), width=1)
        for circle in view.get('circles') or []:
            cx, cy, r = circle['cx'], circle['cy'], circle['r']
            a = point(ox + cx - r, oy + cy - r)
            b = point(ox + cx + r, oy + cy + r)
            draw.ellipse([min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])],
                         outline=(200, 30, 30), width=1)
        bbox = view.get('bboxMm') or [0, 0, 0, 0]
        pa = point(ox, oy)
        pb = point(ox + bbox[2], oy + bbox[3])
        draw.rectangle([min(pa[0], pb[0]), min(pa[1], pb[1]), max(pa[0], pb[0]), max(pa[1], pb[1])],
                       outline=(30, 90, 220), width=1)
        draw.text(point(ox, oy + bbox[3] + 2.0), '%s:%s %.1f×%.1f' % (
            view.get('id'), view.get('role'), bbox[2], bbox[3]), fill=(30, 90, 220))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    image.save(path)
    return path


# 主流程


def extract_dxf(source, out_dir, render_ir_preview=True, keep_splines=False):
    warnings = []
    os.makedirs(out_dir, exist_ok=True)
    source_abs = os.path.abspath(source)
    if not os.path.isfile(source_abs):
        raise FileNotFoundError('输入文件不存在：' + source_abs)
    if source_abs.lower().endswith('.dwg'):
        dxf_path, converter, convert_warnings, attempts = convert_dwg(source_abs, out_dir)
        warnings.extend(convert_warnings)
    elif source_abs.lower().endswith('.dxf'):
        dxf_path, converter, attempts = source_abs, 'already-dxf', []
    else:
        raise ValueError('仅支持 .dwg / .dxf 输入：' + source_abs)
    doc, load_warning = load_dxf(dxf_path)
    if load_warning:
        warnings.append(load_warning)
    raw = scan_doc(doc, warnings, keep_splines=keep_splines)
    if not raw['geometry']:
        raise RuntimeError('DXF 模型空间没有可识别几何实体')
    calibration, factor = calibrate(doc, raw, warnings)
    frame, title_box = detect_frame(raw, factor, warnings)
    clusters = cluster_views(raw, factor, frame, title_box, warnings)
    if not clusters:
        raise RuntimeError('未能从 DXF 切出任何视图（几何过少或全部被图框过滤）')
    views = []
    for cluster in clusters:
        view = build_view(cluster, cluster['order'], raw, factor, frame, warnings)
        if view['bboxMm'][2] < 1e-3 or view['bboxMm'][3] < 1e-3:
            continue
        views.append(view)
    # 过滤明显的表格/标题栏残余：无环且文字很多
    filtered = []
    for view in views:
        loop_count = len(view['loops'])
        text_count = len(view['texts'])
        if loop_count == 0 and text_count > 12 and len(view['segments']) < 40:
            warnings.append('剔除疑似表格/文字块视图 %s（%d 文字 / %d 线段）'
                            % (view['id'], text_count, len(view['segments'])))
            continue
        filtered.append(view)
    for order, view in enumerate(filtered, start=1):
        view['id'] = 'v%d' % order
    views = filtered
    extents = raw['geometry']
    page_x0 = min(item['box'][0] for item in extents) * factor
    page_y0 = min(item['box'][1] for item in extents) * factor
    page_x1 = max(item['box'][2] for item in extents) * factor
    page_y1 = max(item['box'][3] for item in extents) * factor
    if frame:
        page_x0 = min(page_x0, frame[0] * factor)
        page_y0 = min(page_y0, frame[1] * factor)
        page_x1 = max(page_x1, frame[2] * factor)
        page_y1 = max(page_y1, frame[3] * factor)
    title = extract_title(raw, source_abs, warnings)
    ir = {
        'schema': SCHEMA,
        'source': {
            'file': source_abs,
            'kind': 'dwg' if source_abs.lower().endswith('.dwg') else 'dxf',
            'page': 1,
            'sha256': hashlib.sha256(open(source_abs, 'rb').read()).hexdigest(),
            'units': 'mm',
            'dxfPath': os.path.abspath(dxf_path),
            'converter': converter,
        },
        'title': title,
        'calibration': calibration,
        'page': {
            'widthMm': round(page_x1 - page_x0, 3),
            'heightMm': round(page_y1 - page_y0, 3),
            'originMm': [round(page_x0, 3), round(page_y0, 3)],
        },
        'views': views,
        'bom': [],
        'texts': [{'text': item['text'], 'x': round(item['x'] * factor, 2),
                   'y': round(item['y'] * factor, 2),
                   'heightMm': round((item.get('height') or 0) * factor, 2)}
                  for item in raw['texts'][:600]],
        'warnings': warnings,
        'extraction': {
            'entityCounts': raw['entityCounts'],
            'layerCounts': dict(sorted(raw['layerCounts'].items(), key=lambda item: -item[1])[:20]),
            'insertCount': raw['insertCount'],
            'explodedInsertCount': raw['explodedInsertCount'],
            'dimensionEntityCount': len(raw['dimensions']),
            'circleEntityCount': len(raw['circles']),
            'arcEntityCount': len(raw['arcs']),
            'hatchEntityCount': len(raw['hatches']),
            'frameDetected': bool(frame),
            'titleBoxMm': [round(value * factor, 2) for value in title_box] if title_box else None,
            'conversionAttempts': attempts,
        },
    }
    # 角色推断（view_roles.py 与本文件同目录）
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from view_roles import assign_roles
        role_summary = assign_roles(ir)
        ir['extraction']['roleSummary'] = {
            'pairing': role_summary.get('pairing'),
            'checks': role_summary.get('checks'),
        }
    except Exception as error:  # noqa: BLE001
        warnings.append('视图角色推断失败：%s' % str(error)[:200])
        role_summary = {}
    # 输出
    ir_path = os.path.join(out_dir, 'ir.json')
    with open(ir_path, 'w', encoding='utf-8') as handle:
        json.dump(ir, handle, ensure_ascii=False, indent=1)
        handle.write('\n')
    preview = None
    if render_ir_preview:
        try:
            preview = render_preview(ir, os.path.join(out_dir, 'ir-preview.png'))
        except Exception as error:  # noqa: BLE001
            warnings.append('IR 预览渲染失败：%s' % str(error)[:160])
    summary = {
        'ok': True,
        'ir': os.path.abspath(ir_path),
        'preview': os.path.abspath(preview) if preview else None,
        'source': source_abs,
        'dxf': os.path.abspath(dxf_path),
        'converter': converter,
        'calibration': calibration,
        'title': {key: title[key] for key in ('name', 'drawingNumber', 'material', 'scaleText', 'thicknessMm')},
        'pageMm': [round(page_x1 - page_x0, 2), round(page_y1 - page_y0, 2)],
        'viewCount': len(views),
        'views': [{'id': view['id'], 'role': view['role'], 'roleConfidence': view['roleConfidence'],
                   'sizeMm': [view['bboxMm'][2], view['bboxMm'][3]],
                   'segments': len(view['segments']), 'arcs': len(view['arcs']),
                   'circles': len(view['circles']), 'loops': len(view['loops']),
                   'innerLoops': len([loop for loop in view['loops'] if loop['kind'] == 'inner']),
                   'dimensions': len(view['dimensions']), 'viewKind': view['viewKind'],
                   'profileDegraded': view['profileDegraded'], 'openEdges': view['openEdges']}
                  for view in views],
        'rolePairing': ir.get('viewPairing'),
        'warnings': warnings[:40],
    }
    return ir, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='DWG/DXF -> cad-ir/v1')
    parser.add_argument('--input', required=True)
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--no-preview', action='store_true')
    parser.add_argument('--keep-splines', action='store_true', help='保留 SPLINE 描边簇（默认按文字轮廓剔除）')
    args = parser.parse_args(argv)
    try:
        ir, summary = extract_dxf(args.input, args.outdir, render_ir_preview=not args.no_preview,
                                  keep_splines=args.keep_splines)
        emit(summary)
        return 0
    except Exception as error:  # noqa: BLE001
        emit({'ok': False, 'error': str(error)[:800], 'trace': traceback.format_exc(limit=4)})
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
