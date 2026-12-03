"""
图纸 → 3D 确定性重建（fabbox-cadquery 插件）。

一条命令完成：DWG/DXF/PDF（目录或单文件）→ cad-ir/v1 → 重建核心 → STEP/STL/PNG
+ 2D 重投影 overlay + 逐件 recon.json + recon-report.md。

协议与本插件其他 Python 一致：argv[1] 是一个 JSON 请求，stdout 最后一行打印
`FABBOX_DRAWING_RECON_RESULT {json}`；失败也打印结果行并以非 0 退出。

请求字段：
path        文件或目录（目录会扫描 .dwg/.dxf/.pdf，最多 40 个）
outputDir   输出目录（由 host 限制在会话工作区内）
part/parts  可选：按图名/图号/文件名子串筛选
strategy    auto | profile_extrude | multi_view | section_sweep | revolve
thickness   可选：显式板厚 mm（优先级最高）
formats     可选：step/stl/png（默认全出；重投影 overlay 始终生成）
labCore     可选：真实重建核心 reconstruct.py 路径（默认读环境变量）
timeout     可选：单文件重建超时秒数（默认 600）

复用边界：几何提取只调用本插件已有的 drawing_dxf.py（DWG/DXF）与 drawing_views.py
（PDF），不在本模块里重复实现；重建只调用 recon_core/reconstruct.py。
本模块不调用 LLM，也不写工作区之外的文件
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

MARKER = 'FABBOX_DRAWING_RECON_RESULT '
EXTRACT_DXF_MARKER = 'FABBOX_DXF_RESULT '
EXTRACT_PDF_MARKER = 'FABBOX_DRAWINGVIEWS_RESULT '
CORE_MARKER = 'FABBOX_RECON_CORE_RESULT '
CORE_ENV = 'FABBOX_DRAWING_RECON_CORE'
MAX_FILES = 40
HOST_DIR = os.path.dirname(os.path.abspath(__file__))
RECON_CORE_DIR = os.path.join(HOST_DIR, 'recon_core')
IR_BUILDER_BY_EXT = {'.dwg': 'ir_from_dxf.py', '.dxf': 'ir_from_dxf.py', '.pdf': 'ir_from_pdf.py'}
SHEETMETAL_BRIDGE = 'sheetmetal_bridge.py'
SHEETMETAL_MARKER = 'FABBOX_SHEETMETAL_RESULT '
RASTER_UNIT_TO_MM = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 10: 914.4}


# 基础
def clean_text(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def safe_name(value, fallback='part'):
    cleaned = re.sub(r'[^\w\u4e00-\u9fa5.-]+', '_', str(value or '')).strip('._')[:64]
    return cleaned or fallback


def write_json(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
        handle.write('\n')


def read_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def tail(text, limit=800):
    value = str(text or '')
    return value[-limit:] if len(value) > limit else value


def parse_last_json(stdout, marker):
    for line in reversed(str(stdout or '').splitlines()):
        line = line.strip()
        if line.startswith(marker):
            try:
                return json.loads(line[len(marker):])
            except json.JSONDecodeError:
                return None
    return None


def run_python(script_path, payload, timeout_seconds, extra_env=None):
    """
    运行插件内 Python 脚本，返回 (result_json, stderr, returncode)
    """
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    try:
        run = subprocess.run(
            [sys.executable, script_path, json.dumps(payload, ensure_ascii=False)],
            capture_output=True, text=True, timeout=max(30, int(timeout_seconds)), env=env,
        )
    except subprocess.TimeoutExpired:
        return None, '脚本超时（%s 秒）：%s' % (timeout_seconds, os.path.basename(script_path)), -1
    result = parse_last_json(run.stdout, EXTRACT_DXF_MARKER) or parse_last_json(run.stdout, EXTRACT_PDF_MARKER) \
        or parse_last_json(run.stdout, CORE_MARKER)
    return result, tail(run.stderr), run.returncode


# 几何
def polygon_area(points):
    total = 0.0
    for index, point in enumerate(points):
        nxt = points[(index + 1) % len(points)]
        total += point[0] * nxt[1] - nxt[0] * point[1]
    return abs(total) / 2.0


def polygon_bbox(points):
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def point_in_polygon(x, y, polygon):
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def dedupe_points(points):
    result = []
    for point in points:
        value = [round(float(point[0]), 4), round(float(point[1]), 4)]
        if not result or abs(result[-1][0] - value[0]) > 1e-6 or abs(result[-1][1] - value[1]) > 1e-6:
            result.append(value)
    if len(result) >= 2 and abs(result[0][0] - result[-1][0]) < 1e-6 and abs(result[0][1] - result[-1][1]) < 1e-6:
        result.pop()
    return result


def loops_from_segments(segments, tolerance=0.5):
    """
    把 PDF 视图线段按端点吸附串成闭合环（无 profilePoints 时的兜底）
    """
    edges = []
    for segment in segments or []:
        try:
            if 'a' in segment and 'b' in segment:
                a, b = segment['a'], segment['b']
            else:
                a, b = segment[:2], segment[2:4]
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.hypot(bx - ax, by - ay) < 3.0:
            continue
        edges.append(((ax, ay), (bx, by)))
    if not edges or len(edges) > 6000:
        return []
    # 端点聚类后按图找环（只处理 line/rect 段；贝塞尔曲线段跳过）
    nodes = []
    node_of_point = {}

    def node_for(point):
        for index, node in enumerate(nodes):
            if math.hypot(node[0] - point[0], node[1] - point[1]) <= tolerance:
                return index
        nodes.append(point)
        return len(nodes) - 1

    adjacency = {}
    for start, end in edges:
        a, b = node_for(start), node_for(end)
        if a == b:
            continue
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    loops = []
    seen_edges = set()
    for start_node in list(adjacency.keys()):
        for neighbor in list(adjacency[start_node]):
            edge_key = (min(start_node, neighbor), max(start_node, neighbor))
            if edge_key in seen_edges:
                continue
            path = [start_node]
            previous, current = start_node, neighbor
            seen_edges.add(edge_key)
            closed = False
            for _ in range(4000):
                path.append(current)
                if current == start_node:
                    closed = True
                    break
                candidates = [node for node in adjacency.get(current, ()) if node != previous and (min(current, node), max(current, node)) not in seen_edges]
                if not candidates:
                    break
                if len(candidates) > 1:
                    candidates.sort(key=lambda node: math.hypot(nodes[node][0] - nodes[previous][0], nodes[node][1] - nodes[previous][1]))
                previous, current = current, candidates[0]
                seen_edges.add((min(previous, current), max(previous, current)))
            if closed and len(path) >= 4:
                loops.append([list(nodes[node]) for node in path[:-1]])
    cleaned = []
    for loop in loops:
        points = dedupe_points(loop)
        if len(points) >= 3:
            cleaned.append({'points': points, 'area': polygon_area(points)})
    cleaned.sort(key=lambda item: item['area'], reverse=True)
    return cleaned


def circle_ring(cx, cy, radius, samples=48):
    return [
        [round(cx + radius * math.cos(index * 2.0 * math.pi / samples), 4),
         round(cy + radius * math.sin(index * 2.0 * math.pi / samples), 4)]
        for index in range(samples)
    ]


def parse_dimension_texts(texts, view_points=None):
    """
    从视图文字里解析线性/直径尺寸候选（不改图上文字，只做校准与核对线索）
    """
    dimensions = []
    for text_item in texts or []:
        raw = clean_text(text_item.get('text') if isinstance(text_item, dict) else text_item)
        if not raw or len(raw) > 24:
            continue
        match = re.fullmatch(r'([ØΦφRr]?)\s*(\d+(?:\.\d+)?)', raw)
        if not match:
            continue
        value = float(match.group(2))
        if value <= 0 or value > 100000:
            continue
        kind = 'diameter' if match.group(1) in ('Ø', 'Φ', 'φ') else ('radius' if match.group(1) in ('R', 'r') else 'linear')
        position = None
        if isinstance(text_item, dict) and 'x' in text_item and 'y' in text_item:
            position = [round(float(text_item['x']), 3), round(float(text_item['y']), 3)]
        dimensions.append({
            'kind': kind, 'text': raw, 'valueMm': value, 'unit': 'mm',
            'position': position or [0, 0], 'between': None, 'confidence': 0.7,
        })
    return dimensions


def dimension_candidates_from_texts(texts):
    """
    宽松版本：匹配 100、Ø6 这类独立文本，供版图核对与校准提示
    """
    values = []
    for text_item in texts or []:
        raw = clean_text(text_item.get('text') if isinstance(text_item, dict) else text_item)
        match = re.fullmatch(r'([ØΦφRr]?)\s*(\d+(?:\.\d+)?)', raw)
        if match:
            values.append(float(match.group(2)))
    return values


# 提取结果 → IR
def size_of(points):
    bounds = polygon_bbox(points)
    return bounds[2] - bounds[0], bounds[3] - bounds[1]


def dxf_payload_to_ir(payload, file_path):
    """
    drawing_dxf.py 的视图 JSON → cad-ir/v1
    """
    views = []
    warnings = list(payload.get('warnings') or [])
    units = payload.get('units')
    calibration = payload.get('calibration') or {}
    for index, raw_view in enumerate(payload.get('views') or [], start=1):
        width = float(raw_view.get('widthMm') or 0)
        height = float(raw_view.get('heightMm') or 0)
        if width <= 0 or height <= 0:
            continue
        outer_points = dedupe_points(raw_view.get('profilePointsMm') or [])
        outer_loops = []
        if len(outer_points) >= 3 and raw_view.get('profileClosed') is not False:
            outer_loops.append({'points': outer_points, 'kind': 'outer', 'closed': True,
                                'areaMm2': round(polygon_area(outer_points), 3)})
        inner_loops = []
        seen_circle_keys = set()
        for pocket in raw_view.get('pockets') or []:
            points = dedupe_points(pocket.get('pointsMm') or pocket.get('points') or [])
            if len(points) < 3:
                continue
            inner_loops.append({'points': points, 'kind': 'inner', 'closed': True,
                                'areaMm2': round(polygon_area(points), 3), 'source': 'pocket'})
        circles = []
        for circle in raw_view.get('circles') or []:
            try:
                cx, cy, radius = float(circle['x']), float(circle['y']), float(circle['radius'])
            except (KeyError, TypeError, ValueError):
                continue
            if radius <= 0:
                continue
            key = (round(cx, 3), round(cy, 3), round(radius, 3))
            if key in seen_circle_keys:
                continue
            seen_circle_keys.add(key)
            circles.append({'cx': cx, 'cy': cy, 'r': radius, 'source': 'native', 'confidence': 0.95})
        local_texts = raw_view.get('texts') or []
        dimensions = parse_dimension_texts(local_texts)
        for dim in raw_view.get('dimensions') or []:
            try:
                value = float(dim.get('value'))
                position = [float(dim.get('x') or 0), float(dim.get('y') or 0)]
            except (TypeError, ValueError):
                continue
            if not any(abs(item['valueMm'] - value) < 1e-6 for item in dimensions):
                dimensions.append({'kind': 'linear', 'text': ('%g' % value), 'valueMm': value, 'unit': 'mm',
                                   'position': position, 'between': None, 'confidence': 0.6})
        segments = []
        for loop in outer_loops + inner_loops:
            points = loop['points']
            for point_index in range(len(points)):
                a = points[point_index]
                b = points[(point_index + 1) % len(points)]
                segments.append([a[0], a[1], b[0], b[1]])
        for circle in circles:
            ring = circle_ring(circle['cx'], circle['cy'], circle['r'])
            for point_index in range(len(ring)):
                a = ring[point_index]
                b = ring[(point_index + 1) % len(ring)]
                segments.append([a[0], a[1], b[0], b[1]])
        view = {
            'id': 'v%d' % index,
            'role': 'unknown',
            'roleConfidence': 0.0,
            'bboxMm': [0.0, 0.0, round(width, 3), round(height, 3)],
            'segments': segments,
            'arcs': [],
            'circles': circles,
            'loops': outer_loops + inner_loops,
            'texts': [{'text': item.get('text', ''), 'x': item.get('x', 0), 'y': item.get('y', 0),
                       'heightMm': 2.5} for item in local_texts if isinstance(item, dict)][:200],
            'dimensions': dimensions,
            'hatch': {'score': float(raw_view.get('hatchScore') or 0.0), 'areaMm2': float(raw_view.get('hatchAreaMm2') or 0.0)},
            'viewKind': 'section' if raw_view.get('viewKind') == 'section' else 'outline',
            'warnings': [],
        }
        views.append(view)
    return assemble_ir(payload, file_path, 'dwg' if file_path.lower().endswith('.dwg') else 'dxf', views, units, calibration, warnings)


def pdf_payload_to_ir(payload, file_path):
    """
    drawing_views.py 的 PDF 视图 JSON → cad-ir/v1（线段拼环兜底）
    """
    views = []
    warnings = list(payload.get('warnings') or [])
    for index, raw_view in enumerate(payload.get('views') or [], start=1):
        width = float(raw_view.get('widthMm') or 0)
        height = float(raw_view.get('heightMm') or 0)
        if width <= 0 or height <= 0:
            continue
        raw_segments = []
        for segment in raw_view.get('segments') or []:
            if 'a' in segment and 'b' in segment:
                raw_segments.append(segment)
            elif isinstance(segment, (list, tuple)) and len(segment) == 4:
                raw_segments.append({'a': segment[:2], 'b': segment[2:4]})
        loops = loops_from_segments(raw_segments)
        outer_loops = []
        inner_loops = []
        if loops:
            outer_candidate = loops[0]
            outer_points = outer_candidate['points']
            outer_loops.append({'points': outer_points, 'kind': 'outer', 'closed': True,
                                'areaMm2': round(outer_candidate['area'], 3)})
            for candidate in loops[1:]:
                center_point = candidate['points'][0]
                if polygon_area(candidate['points']) < outer_candidate['area'] * 0.98 and point_in_polygon(center_point[0], center_point[1], outer_points):
                    inner_loops.append({'points': candidate['points'], 'kind': 'inner', 'closed': True,
                                        'areaMm2': round(candidate['area'], 3), 'source': 'loop'})
        circles = []
        for circle in raw_view.get('circleCandidates') or []:
            try:
                center = circle['center']
                radius = float(circle['diameterMm']) / 2.0
                cx, cy = float(center[0]), float(center[1])
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            if radius <= 0:
                continue
            circles.append({'cx': round(cx, 4), 'cy': round(cy, 4), 'r': round(radius, 4),
                            'source': 'fit', 'confidence': 0.6})
        local_texts = raw_view.get('texts') or []
        segments = []
        for segment in raw_segments:
            try:
                a, b = segment['a'], segment['b']
                segments.append([float(a[0]), float(a[1]), float(b[0]), float(b[1])])
            except (TypeError, ValueError, IndexError):
                continue
        if not outer_loops:
            warnings.append('PDF 第 %d 个视图未能拼出闭合外轮廓，未参与重建' % index)
            continue
        view = {
            'id': 'v%d' % index,
            'role': 'unknown',
            'roleConfidence': 0.0,
            'bboxMm': [0.0, 0.0, round(width, 3), round(height, 3)],
            'segments': segments,
            'arcs': [],
            'circles': circles,
            'loops': outer_loops + inner_loops,
            'texts': [{'text': item.get('text', ''), 'x': (item.get('at') or [0, 0])[0],
                       'y': (item.get('at') or [0, 0])[1], 'heightMm': 2.5}
                      for item in local_texts if isinstance(item, dict)][:200],
            'dimensions': parse_dimension_texts(local_texts),
            'hatch': {'score': 0.0, 'areaMm2': 0.0},
            'viewKind': 'outline',
            'warnings': [],
        }
        views.append(view)
    calibration = payload.get('sheetCalibration') or {}
    return assemble_ir(payload, file_path, 'pdf', views, None, calibration, warnings)


def assemble_ir(payload, file_path, kind, views, units, calibration, warnings):
    title = payload.get('title') or {}
    if not isinstance(title, dict):
        title = {}
    # 校准口径：显式单位 > 尺寸标注 ≠ 比例文字；未声明单位且无标注一律低置信。
    source = str((calibration or {}).get('source') or '')
    samples = int((calibration or {}).get('samples') or (calibration or {}).get('dimensionSamples') or 0)
    declared_unit = units in RASTER_UNIT_TO_MM if units is not None else False
    if source == 'units' and declared_unit:
        confidence = 'high'
        source_name = 'units'
    elif samples >= 2:
        confidence = 'high'
        source_name = 'dimensions'
    elif source == 'dimension':
        confidence = 'medium'
        source_name = 'dimensions'
    elif source in ('title', 'page-label'):
        confidence = 'medium'
        source_name = 'title'
    elif source == 'units' and not declared_unit:
        confidence = 'low'
        source_name = 'title'
    else:
        confidence = 'low'
        source_name = 'title'
    notes = list(warnings)
    if confidence == 'low':
        notes.append('毫米校准置信度低：图纸未声明单位、也没有可用的尺寸/比例标定；结果必须人工确认')
    # 视图角色：外轮廓面积最大的视图作为主视图（拉伸轮廓来源）。
    candidates = [view for view in views if any(loop['kind'] == 'outer' for loop in view['loops'])]
    main_view = None
    if candidates:
        main_view = max(candidates, key=lambda view: max(
            (loop['areaMm2'] for loop in view['loops'] if loop['kind'] == 'outer'), default=0.0))
        main_view['role'] = 'front'
        main_view['roleConfidence'] = 0.8 if confidence != 'low' else 0.5
    main_points = None
    if main_view is not None:
        for loop in main_view['loops']:
            if loop['kind'] == 'outer':
                main_points = loop['points']
                break
    if main_points is not None:
        main_w, main_h = size_of(main_points)
        side_index = 0
        for view in views:
            if view is main_view:
                continue
            outer = next((loop for loop in view['loops'] if loop['kind'] == 'outer'), None)
            if outer is None:
                continue
            width, height = size_of(outer['points'])
            if abs(width - main_w) <= 0.2 and abs(height - main_h) <= 0.2:
                view['role'] = 'detail'
                view['roleConfidence'] = 0.3
            elif abs(width - main_w) <= 0.2 or abs(height - main_h) <= 0.2:
                view['role'] = 'top' if side_index == 0 else 'right'
                view['roleConfidence'] = 0.5
                side_index += 1
            else:
                view['role'] = 'unknown'
                view['roleConfidence'] = 0.2
    bom = []
    for row in payload.get('bom') or []:
        if not isinstance(row, dict):
            continue
        bom.append({
            'index': row.get('seq') or len(bom) + 1,
            'partNumber': str(row.get('code') or ''),
            'name': str(row.get('name') or ''),
            'qty': row.get('qty') or 1,
            'material': str(row.get('material') or ''),
        })
    raw_name = clean_text(title.get('name'))
    # 标题栏启发式可能把「比例 1:1」当成名称；这类比例文字不能当零件名。
    if re.fullmatch(r'(?:比例|scale)?\s*\d+\s*[:：]\s*\d+', raw_name, re.IGNORECASE):
        raw_name = ''
    if not raw_name and payload.get('file'):
        raw_name = os.path.splitext(str(payload.get('file')))[0]
    title['name'] = raw_name
    ir = {
        'schema': 'cad-ir/v1',
        'source': {
            'file': os.path.abspath(file_path),
            'kind': kind,
            'units': 'mm',
        },
        'title': {
            'name': clean_text(title.get('name')),
            'drawingNumber': clean_text(title.get('number')),
            'material': clean_text(title.get('material')),
            'scaleText': clean_text(title.get('scale')),
            'weightG': title.get('weightG'),
        },
        'calibration': {
            'mmPerUnit': 1.0,
            'source': source_name,
            'samples': samples,
            'confidence': confidence,
        },
        'page': {
            'widthMm': round(max((view['bboxMm'][2] for view in views), default=0.0), 3),
            'heightMm': round(max((view['bboxMm'][3] for view in views), default=0.0), 3),
        },
        'views': views,
        'bom': bom,
        'texts': [],
        'warnings': notes,
    }
    return ir


# 板厚推断
def infer_thickness(ir, explicit_thickness):
    """
    显式厚度 > 与主视图共享尺寸的侧视图。返回 (thickness, source_note)
    """
    if explicit_thickness is not None:
        try:
            value = float(explicit_thickness)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value, '用户显式板厚'
    main_view = next((view for view in ir.get('views') or [] if view.get('role') == 'front'), None)
    if main_view is None:
        return None, ''
    outer = next((loop for loop in main_view.get('loops') or [] if loop.get('kind') == 'outer'), None)
    if outer is None:
        return None, ''
    main_w, main_h = size_of(outer['points'])
    candidates = []
    for view in ir.get('views') or []:
        if view is main_view:
            continue
        side = next((loop for loop in view.get('loops') or [] if loop.get('kind') == 'outer'), None)
        if side is None:
            continue
        width, height = size_of(side['points'])
        if abs(width - main_w) <= 0.2 and height < min(main_w, main_h) * 0.75:
            candidates.append(round(height, 3))
        elif abs(height - main_h) <= 0.2 and width < min(main_w, main_h) * 0.75:
            candidates.append(round(width, 3))
    if not candidates:
        return None, ''
    candidates.sort()
    return candidates[len(candidates) // 2], '侧视图公共尺寸（候选 %s mm）' % json.dumps(candidates, ensure_ascii=False)


# 主流程
def vendored_ir_script(ext):
    """
    返回插件内置 IR 构建脚本路径；不存在时返回 None（回退到旧提取链路）
    """
    name = IR_BUILDER_BY_EXT.get(ext)
    if name is None:
        return None
    path = os.path.join(RECON_CORE_DIR, name)
    return path if os.path.isfile(path) else None


def extract_vendored_ir(target, ir_script, extract_dir, timeout_seconds):
    """
    用内置重建核心的 IR 构建器提取（DWG/DXF/PDF 共用 cad-ir/v1），失败返回 None 由旧链路兜底
    """
    stem = safe_name(os.path.splitext(os.path.basename(target))[0])
    ir_dir = os.path.join(extract_dir, stem + '-ir')
    try:
        os.makedirs(ir_dir, exist_ok=True)
    except OSError:
        return None
    env = dict(os.environ)
    # 复用插件既有的 ODA 解析（仓库开发态 / 安装态 / ~/.fabbox-dsh 都覆盖），避免再写一份路径。
    try:
        from dwg_convert import find_oda
        oda = find_oda()
        if oda and not env.get('ODA_FILE_CONVERTER'):
            env['ODA_FILE_CONVERTER'] = oda
    except Exception:
        pass
    command = [sys.executable, ir_script, '--input', target, '--outdir', ir_dir]
    try:
        run = subprocess.run(command, capture_output=True, text=True,
                             timeout=max(60, int(timeout_seconds)), env=env)
    except (subprocess.TimeoutExpired, OSError):
        return None
    ir_path = os.path.join(ir_dir, 'ir.json')
    if not os.path.isfile(ir_path):
        return None
    try:
        ir = read_json(ir_path)
    except (OSError, ValueError):
        return None
    if not isinstance(ir, dict) or not isinstance(ir.get('views'), list) or not ir['views']:
        return None
    entry = {'file': target, 'kind': os.path.splitext(target)[1].lstrip('.').lower(),
             'payload': None, 'error': None, 'irPath': ir_path, 'ir': ir, 'extractStderr': tail(run.stderr)}
    return entry


def extract_sources(input_path, files_filter, extract_dir, timeout_seconds):
    """
    返回 [{file, kind, payload, error}]，payload 是插件提取脚本产出的视图 JSON
    """
    targets = []
    if os.path.isdir(input_path):
        names = sorted(
            name for name in os.listdir(input_path)
            if name.lower().endswith(('.dxf', '.dwg', '.pdf'))
        )
        targets = [os.path.join(input_path, name) for name in names][:MAX_FILES]
        if len(names) > MAX_FILES:
            targets = targets[:MAX_FILES]
    elif os.path.isfile(input_path):
        targets = [input_path]
    else:
        return [{'file': input_path, 'kind': 'unknown', 'error': '输入路径不存在：' + input_path}]
    if not targets:
        return [{'file': input_path, 'kind': 'unknown', 'error': '目录中没有 .dxf/.dwg/.pdf 文件'}]
    host_dir = os.path.dirname(os.path.abspath(__file__))
    results = []
    for target in targets:
        ext = os.path.splitext(target)[1].lower()
        entry = {'file': target, 'kind': ext.lstrip('.'), 'payload': None, 'error': None}
        ir_script = vendored_ir_script(ext)
        if ir_script is not None:
            vendored = extract_vendored_ir(target, ir_script, extract_dir, timeout_seconds)
            if vendored is not None:
                results.append(vendored)
                continue
        try:
            if ext in ('.dxf', '.dwg'):
                script = os.path.join(host_dir, 'drawing_dxf.py')
                result, stderr, code = run_python(script, {'path': target, 'outputDir': extract_dir}, timeout_seconds)
                if not result or result.get('ok') is not True:
                    entry['error'] = 'DWG/DXF 提取失败：' + str((result or {}).get('error') or tail(stderr) or ('退出码 %s' % code))
                    entry['suggestion'] = '确认文件未损坏、Python 可导入 ezdxf；DWG 需要 ODA File Converter 或 LibreDWG（dwg2dxf）。'
                    results.append(entry)
                    continue
                json_path = os.path.join(extract_dir, os.path.splitext(os.path.basename(target))[0] + '.json')
                if not os.path.isfile(json_path):
                    entry['error'] = '提取脚本没有写出视图 JSON：' + json_path
                    results.append(entry)
                    continue
                entry['payload'] = read_json(json_path)
            elif ext == '.pdf':
                script = os.path.join(host_dir, 'drawing_views.py')
                result, stderr, code = run_python(
                    script,
                    {'path': os.path.dirname(os.path.abspath(target)),
                     'outputDir': extract_dir,
                     'files': [os.path.basename(target)]},
                    timeout_seconds,
                )
                if not result or result.get('ok') is not True:
                    entry['error'] = 'PDF 提取失败：' + str((result or {}).get('error') or tail(stderr) or ('退出码 %s' % code))
                    entry['suggestion'] = '确认该 Python 可导入 PyMuPDF（fitz）；扫描件 PDF 需要先做栅格链路（image_cad_ocr / image_cad_to_3d）。'
                    results.append(entry)
                    continue
                json_path = os.path.join(extract_dir, os.path.splitext(os.path.basename(target))[0] + '.json')
                if not os.path.isfile(json_path):
                    entry['error'] = 'PDF 提取脚本没有写出视图 JSON：' + json_path
                    results.append(entry)
                    continue
                entry['payload'] = read_json(json_path)
            else:
                entry['error'] = '不支持的文件类型：' + ext + '（支持 .dxf / .dwg / .pdf）'
                entry['suggestion'] = '图片请先走 image_cad_ocr / image_cad_to_3d，或提供 DXF/PDF 矢量图纸。'
        except Exception as exc:  # noqa: BLE001 - 单文件失败不阻断其它文件
            entry['error'] = '提取异常：' + str(exc)
        results.append(entry)
    return results


def payload_to_ir(entry):
    if entry.get('irPath'):
        return entry.get('ir') or read_json(entry['irPath'])
    ext = os.path.splitext(entry['file'])[1].lower()
    payload = entry['payload'] or {}
    if ext == '.pdf':
        return pdf_payload_to_ir(payload, entry['file'])
    return dxf_payload_to_ir(payload, entry['file'])


def part_label(ir, file_path):
    title = ir.get('title') or {}
    name = clean_text(title.get('name')) or os.path.splitext(os.path.basename(file_path))[0]
    number = clean_text(title.get('drawingNumber'))
    return name + ((' · ' + number) if number and number not in name else '')


def run_adapter(adapter_path, ir_path, out_dir, strategy, thickness, name, lab_core, timeout_seconds):
    args = [sys.executable, adapter_path, '--ir', ir_path, '--outdir', out_dir,
            '--strategy', strategy or 'profile_extrude', '--name', name]
    if thickness is not None:
        args.extend(['--thickness', str(thickness)])
    env = dict(os.environ)
    if lab_core:
        env[CORE_ENV] = lab_core
    try:
        run = subprocess.run(args, capture_output=True, text=True, timeout=max(60, int(timeout_seconds)), env=env)
    except subprocess.TimeoutExpired:
        return None, '重建核心超时（%s 秒）' % timeout_seconds
    result = parse_last_json(run.stdout, CORE_MARKER)
    if result is None:
        return None, '重建核心没有返回结果。STDERR：' + tail(run.stderr, 600)
    if result.get('ok') is not True:
        return result, str(result.get('error') or '重建核心失败')
    return result, None


def build_report(set_payload, request):
    lines = [
        '# 图纸确定性重建报告',
        '',
        '- 生成时间：' + set_payload['generatedAt'],
        '- 输入：`' + str(request['path']) + '`',
        '- 策略：' + str(set_payload['strategy']) + '（确定性链路，不调用 LLM 猜几何）',
        '- 输出目录：`' + set_payload['outputDir'] + '`',
        '',
        '| 零件 | 状态 | bbox (mm) | 体积 (mm³) | 重投影 IoU | needsReview |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    for part in set_payload['parts']:
        geometry = part.get('geometry') or {}
        bbox = geometry.get('bboxMm')
        iou = ((part.get('verification') or {}).get('views') or {}).get('front', {}).get('iou')
        status = 'ok' if part.get('ok') else '失败'
        if part.get('needsReview') and part.get('ok'):
            status = 'ok（需人工确认）'
        lines.append('| %s | %s | %s | %s | %s | %s |' % (
            part['name'], status,
            ' × '.join('%.2f' % value for value in bbox) if bbox else '-',
            ('%.1f' % geometry['volumeMm3']) if geometry.get('volumeMm3') is not None else '-',
            ('%.3f' % iou) if iou is not None else '-',
            '是' if part.get('needsReview') else '否',
        ))
    summary = set_payload['summary']
    lines.extend([
        '',
        '汇总：共 %d 件，成功 %d 件，失败 %d 件，其中 %d 件 needsReview 必须人工确认。' % (
            summary['parts'], summary['ok'], summary['failed'], summary['needsReview']),
        '',
        '## 零件详情',
    ])
    for part in set_payload['parts']:
        lines.extend(['', '### ' + part['name']])
        lines.append('- 来源：`' + str(part.get('file') or '') + '`；视图 %s 个；主视图 %s' % (
            part.get('viewCount', '-'), part.get('profileView') or '-'))
        calibration = part.get('calibration') or {}
        lines.append('- 校准：来源 %s，置信度 %s' % (calibration.get('source', '-'), calibration.get('confidence', '-')))
        if part.get('error'):
            lines.append('- 错误：' + part['error'])
        if part.get('assumptions'):
            lines.append('- 假设：')
            lines.extend(['  - ' + item for item in part['assumptions']])
        if part.get('reviewReasons'):
            lines.append('- 待人工确认：')
            lines.extend(['  - ' + item for item in part['reviewReasons']])
        if part.get('checks'):
            lines.append('- 检查：')
            lines.extend(['  - %s %s：%s' % ('✓' if check.get('ok') else '✗', check.get('name'), check.get('detail')) for check in part['checks']])
        verification = part.get('verification') or {}
        for view_id, metrics in (verification.get('views') or {}).items():
            lines.append('- 重投影 %s：IoU %s（图纸覆盖率 %s / 模型覆盖率 %s，投影 %s）' % (
                view_id, metrics.get('iou'), metrics.get('drawingCoverage'), metrics.get('modelCoverage'), metrics.get('projection', '-')))
        if part.get('files'):
            lines.append('- 文件：')
            lines.extend(['  - `' + str(path) + '`' for path in part['files'] if path])
        if part.get('needsReview'):
            lines.append('- **needsReview=true：结果仅供核对，禁止据此声称可制造；必须人工确认假设与 overlay。**')
    lines.extend(['', '## 说明与下一步', ''])
    if set_payload['warnings']:
        lines.extend(['- 提取警告：'])
        lines.extend(['  - ' + item for item in set_payload['warnings']])
    lines.extend([
        '- 本报告由确定性链路生成：提取复用插件既有 DWG/DXF/PDF 解析，重建调用 cad-ir/v1 重建核心；没有 LLM 参与几何猜测。',
        '- 人工核对顺序：先看 `overlay-front.png` 的红蓝差异，再核对 bbox/孔径与图纸标注，最后确认 assumptions。',
        '- 策略由内置重建核心执行；多视图 / 剖面扫掠 / 回转体需核心支持对应策略。',
    ])
    if any(part.get('needsReview') for part in set_payload['parts']):
        lines.append('- 存在 needsReview 零件：交付前必须让用户确认，不得直接用于加工。')
    return '\n'.join(lines) + '\n'


def run_sheetmetal_bridge(file_path, out_dir, timeout_seconds):
    """
    调用折弯钣金专用重建桥；返回归一化 recon 或 None（失败/低置信由通用核心兜底）
    """
    bridge = os.path.join(HOST_DIR, SHEETMETAL_BRIDGE)
    if not os.path.isfile(bridge):
        return None
    try:
        run = subprocess.run([sys.executable, bridge, '--input', file_path, '--outdir', out_dir],
                             capture_output=True, text=True, timeout=max(120, int(timeout_seconds)))
    except (subprocess.TimeoutExpired, OSError):
        return None
    result = parse_last_json(run.stdout, SHEETMETAL_MARKER)
    if not isinstance(result, dict) or result.get('ok') is not True:
        return None
    # 只有全部自检通过（needsReview=False）才采用钣金专用结果；否则交给通用核心，避免两套假设混用。
    if result.get('needsReview') is not False:
        return None
    recon_path = result.get('recon')
    recon = read_json(recon_path) if isinstance(recon_path, str) and os.path.isfile(recon_path) else None
    if not isinstance(recon, dict):
        recon = result
    return {'bridge': result, 'recon': recon}


def sheetmetal_result(request, out_dir, timeout_seconds):
    """
    单文件 DWG/DXF 的折弯钣金快速路径（C/L/U/Z 截面）。命中时直接返回完整结果，否则 None
    """
    path = os.path.abspath(str(request['path']))
    stem = safe_name(os.path.splitext(os.path.basename(path))[0])
    part_dir = os.path.join(out_dir, 'parts', stem)
    started = time.time()
    attempt = run_sheetmetal_bridge(path, part_dir, timeout_seconds)
    if attempt is None:
        return None
    recon = attempt['recon']
    bridge = attempt['bridge']
    geometry = recon.get('geometry') or bridge.get('geometry') or {}
    verification = recon.get('verification') or bridge.get('verification') or {}
    files = []
    for key in ('step', 'stl', 'png', 'overlay'):
        value = (recon.get('files') or {}).get(key)
        if isinstance(value, str) and os.path.isfile(value):
            files.append(os.path.relpath(value, out_dir))
    if not any(item.lower().endswith('.step') for item in files):
        return None
    view_sizes = ((recon.get('views') or {}).get('sizesMm') or {})
    component = clean_text(recon.get('component')) or stem
    part = {
        'name': stem,
        'label': component,
        'file': path,
        'ok': True,
        'needsReview': False,
        'error': None,
        'suggestion': None,
        'strategy': 'section_sweep',
        'viewCount': len(view_sizes),
        'profileView': 'sheetmetal-section',
        'profileSizeMm': None,
        'thicknessMm': (recon.get('params') or {}).get('thicknessMm'),
        'thicknessSource': '折弯截面厚度（自检通过）',
        'calibration': {'source': 'units', 'confidence': 'high'},
        'irPath': None,
        'assumptions': list(recon.get('assumptions') or []),
        'reviewReasons': [],
        'checks': recon.get('checks') or [],
        'files': files,
        'geometry': geometry,
        'verification': verification,
    }
    set_payload = {
        'schema': 'cad-recon-set/v1',
        'generatedAt': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'source': path,
        'outputDir': out_dir,
        'strategy': 'section_sweep',
        'parts': [part],
        'summary': {'parts': 1, 'ok': 1, 'failed': 0, 'needsReview': 0},
        'warnings': [],
        'elapsedMs': int((time.time() - started) * 1000),
    }
    recon_path = os.path.join(out_dir, 'recon.json')
    write_json(recon_path, set_payload)
    report_path = os.path.join(out_dir, 'recon-report.md')
    with open(report_path, 'w', encoding='utf-8') as handle:
        handle.write(build_report(set_payload, request))
    return {
        'ok': True,
        'summary': set_payload['summary'],
        'parts': [{
            'name': part['name'],
            'label': part['label'],
            'ok': True,
            'needsReview': False,
            'error': None,
            'suggestion': None,
            'bboxMm': geometry.get('bboxMm'),
            'volumeMm3': geometry.get('volumeMm3'),
            'holeCount': geometry.get('holeCount'),
            'iou': ((verification.get('views') or {}).get('front') or {}).get('iou'),
            'thicknessMm': part['thicknessMm'],
            'assumptions': part['assumptions'],
            'reviewReasons': [],
            'files': [os.path.join(out_dir, item) for item in files],
        }],
        'reconPath': recon_path,
        'reportPath': report_path,
        'warnings': [],
        'elapsedMs': set_payload['elapsedMs'],
    }


def reconstruct(request):
    started = time.time()
    out_dir = os.path.abspath(request['outputDir'])
    os.makedirs(out_dir, exist_ok=True)
    extract_dir = os.path.join(out_dir, '_extract')
    os.makedirs(extract_dir, exist_ok=True)
    strategy = request.get('strategy') or 'auto'
    timeout_seconds = max(60, int(request.get('timeout') or 600))
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    adapter_path = os.path.join(plugin_dir, 'recon_core_bridge.py')
    if not os.path.isfile(adapter_path):
        raise RuntimeError('插件缺少重建核心（recon_core_bridge.py），无法重建')
    lab_core = clean_text(request.get('labCore') or os.environ.get(CORE_ENV))
    # 折弯钣金件优先走专用重建（C/L/U/Z 截面 + 翼缘孔映射）；只有全部自检通过才采用。
    requested_path = str(request.get('path') or '')
    requested_ext = os.path.splitext(requested_path)[1].lower()
    if strategy == 'auto' and os.path.isfile(requested_path) and requested_ext in ('.dwg', '.dxf'):
        sheetmetal = sheetmetal_result(request, out_dir, timeout_seconds)
        if sheetmetal is not None:
            return sheetmetal
    sources = extract_sources(request['path'], request.get('parts'), extract_dir, timeout_seconds)
    parts_requested = request.get('parts') or []
    if isinstance(parts_requested, str):
        parts_requested = [parts_requested]
    if request.get('part'):
        parts_requested = list(parts_requested) + [request['part']]
    parts_requested = [str(item) for item in parts_requested if str(item).strip()]
    parts = []
    warnings = []
    used_names = set()
    for entry in sources:
        if entry.get('payload') is None and not entry.get('irPath'):
            parts.append({
                'name': os.path.splitext(os.path.basename(entry['file']))[0],
                'file': entry['file'], 'ok': False, 'needsReview': True,
                'error': entry.get('error'), 'suggestion': entry.get('suggestion'),
                'assumptions': [], 'reviewReasons': ['图纸解析失败'], 'checks': [],
                'files': [], 'viewCount': 0, 'calibration': {},
            })
            continue
        ir = payload_to_ir(entry)
        label = part_label(ir, entry['file'])
        if parts_requested and not any(token.lower() in (label + ' ' + os.path.basename(entry['file'])).lower() for token in parts_requested):
            continue
        base_name = safe_name(os.path.splitext(os.path.basename(entry['file']))[0])
        unique_name = base_name
        suffix = 2
        while unique_name in used_names:
            unique_name = base_name + '-' + str(suffix)
            suffix += 1
        used_names.add(unique_name)
        part_dir = os.path.join(out_dir, 'parts', unique_name)
        os.makedirs(part_dir, exist_ok=True)
        ir_path = os.path.join(part_dir, 'ir.json')
        write_json(ir_path, ir)
        thickness, thickness_source = infer_thickness(ir, request.get('thickness'))
        main_view = next((view for view in ir.get('views') or [] if view.get('role') == 'front'), None)
        profile_info = {}
        if main_view is not None:
            outer = next((loop for loop in main_view.get('loops') or [] if loop.get('kind') == 'outer'), None)
            if outer is not None:
                profile_info = {'widthMm': round(size_of(outer['points'])[0], 3),
                                'heightMm': round(size_of(outer['points'])[1], 3)}
        part = {
            'name': unique_name,
            'label': label,
            'file': entry['file'],
            'ok': False,
            'needsReview': True,
            'error': None,
            'suggestion': None,
            'strategy': strategy,
            'viewCount': len(ir.get('views') or []),
            'profileView': (main_view or {}).get('id'),
            'profileSizeMm': [profile_info.get('widthMm'), profile_info.get('heightMm')] if profile_info else None,
            'thicknessMm': thickness,
            'thicknessSource': thickness_source,
            'calibration': ir.get('calibration'),
            'irPath': ir_path,
            'assumptions': [],
            'reviewReasons': [],
            'checks': [],
            'files': [],
            'geometry': {},
            'verification': {'views': {}, 'dimensions': [], 'score': 0.0},
        }
        calibration = ir.get('calibration') or {}
        if calibration.get('confidence') == 'low':
            part['reviewReasons'].append('图纸未声明单位且无有效尺寸/比例标定，毫米尺寸不可信')
        if thickness is None and not entry.get('irPath'):
            part['error'] = '无法确定板厚：图纸缺少侧视图/剖面图，且未传 thickness。请补充侧视尺寸或显式传 thickness（mm）。'
            part['reviewReasons'].append('板厚未确定（禁止猜测）')
            parts.append(part)
            warnings.append('%s：%s' % (unique_name, part['error']))
            continue
        if thickness is not None:
            part['assumptions'].append(
                ('板厚 %.3f mm 取自%s' % (thickness, thickness_source)) if thickness_source else ('板厚 %.3f mm 取自显式参数' % thickness)
            )
        recon_dir = os.path.join(part_dir, 'recon')
        os.makedirs(recon_dir, exist_ok=True)
        core_result, core_error = run_adapter(adapter_path, ir_path, recon_dir, strategy, thickness, unique_name, lab_core, timeout_seconds)
        recon_path = os.path.join(recon_dir, 'recon.json')
        recon = read_json(recon_path) if os.path.isfile(recon_path) else None
        if core_result is None or recon is None:
            part['error'] = '重建核心失败：' + str(core_error or (core_result or {}).get('error') or '未知错误')
            part['reviewReasons'].append('重建核心失败')
            parts.append(part)
            warnings.append('%s：%s' % (unique_name, part['error']))
            continue
        # 核心产物路径只保留工作区相对路径，交给 host 做交付物校验。
        files = []
        for key in ('step', 'stl', 'png', 'overlay'):
            value = (recon.get('files') or {}).get(key)
            if isinstance(value, str) and os.path.isfile(value):
                files.append(os.path.relpath(value, out_dir))
        part['files'] = files
        part['geometry'] = recon.get('geometry') or {}
        if part.get('thicknessMm') is None and isinstance(part['geometry'].get('bboxMm'), list):
            try:
                edges = [abs(float(value)) for value in part['geometry']['bboxMm'] if abs(float(value)) > 1e-9]
                if edges:
                    part['thicknessMm'] = round(min(edges), 3)
            except (TypeError, ValueError):
                pass
        part['verification'] = recon.get('verification') or {'views': {}, 'dimensions': [], 'score': 0.0}
        part['checks'] = recon.get('checks') or []
        part['assumptions'].extend(recon.get('assumptions') or [])
        part['reviewReasons'].extend(recon.get('reviewReasons') or [])
        part['needsReview'] = bool(recon.get('needsReview'))
        part['ok'] = bool(recon.get('needsReview') is not None and (recon.get('files') or {}).get('step'))
        if recon.get('error'):
            part['error'] = recon['error']
            part['ok'] = False
        if part['ok'] is False and part['error'] is None:
            part['error'] = '重建核心没有生成 STEP'
        if calibration.get('confidence') == 'low':
            part['needsReview'] = True
        if part['needsReview']:
            part['reviewReasons'].append('needsReview：交付前必须人工确认（禁止声称已通过自检/可制造）')
        parts.append(part)

    if not parts:
        raise RuntimeError('没有可处理的零件：' + (('按 part/parts 过滤后为空：' + json.dumps(parts_requested, ensure_ascii=False)) if parts_requested else '输入中没有可解析的图纸'))
    ok_parts = [part for part in parts if part.get('ok')]
    summary = {
        'parts': len(parts),
        'ok': len(ok_parts),
        'failed': len(parts) - len(ok_parts),
        'needsReview': len([part for part in parts if part.get('needsReview')]),
    }
    set_payload = {
        'schema': 'cad-recon-set/v1',
        'generatedAt': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'source': os.path.abspath(request['path']),
        'outputDir': out_dir,
        'strategy': strategy,
        'parts': parts,
        'summary': summary,
        'warnings': warnings,
        'elapsedMs': int((time.time() - started) * 1000),
    }
    recon_path = os.path.join(out_dir, 'recon.json')
    write_json(recon_path, set_payload)
    report_path = os.path.join(out_dir, 'recon-report.md')
    with open(report_path, 'w', encoding='utf-8') as handle:
        handle.write(build_report(set_payload, request))
    result = {
        'ok': len(ok_parts) > 0,
        'summary': summary,
        'parts': [{
            'name': part['name'],
            'label': part.get('label'),
            'ok': part.get('ok'),
            'needsReview': part.get('needsReview'),
            'error': part.get('error'),
            'suggestion': part.get('suggestion'),
            'bboxMm': (part.get('geometry') or {}).get('bboxMm'),
            'volumeMm3': (part.get('geometry') or {}).get('volumeMm3'),
            'holeCount': (part.get('geometry') or {}).get('holeCount'),
            'iou': ((part.get('verification') or {}).get('views') or {}).get('front', {}).get('iou'),
            'thicknessMm': part.get('thicknessMm'),
            'assumptions': part.get('assumptions'),
            'reviewReasons': part.get('reviewReasons'),
            'files': [os.path.join(out_dir, item) for item in part.get('files') or []],
        } for part in parts],
        'reconPath': recon_path,
        'reportPath': report_path,
        'warnings': warnings,
        'elapsedMs': set_payload['elapsedMs'],
    }
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(MARKER + json.dumps({'ok': False, 'error': 'usage: drawing_reconstruct.py <json-request>'}, ensure_ascii=False))
        return 2
    try:
        request = json.loads(argv[0])
    except json.JSONDecodeError as error:
        print(MARKER + json.dumps({'ok': False, 'error': '请求 JSON 解析失败：' + str(error)}, ensure_ascii=False))
        return 2
    path = clean_text(request.get('path'))
    output_dir = clean_text(request.get('outputDir'))
    if not path or not output_dir:
        print(MARKER + json.dumps({'ok': False, 'error': '请求缺少 path 或 outputDir'}, ensure_ascii=False))
        return 2
    if not os.path.exists(path):
        print(MARKER + json.dumps({'ok': False, 'error': '输入路径不存在：' + path,
                                   'suggestion': '确认图纸路径（工作区相对路径或绝对只读路径）；目录请输入包含图纸的文件夹。'}, ensure_ascii=False))
        return 1
    if not os.path.isdir(os.path.dirname(os.path.abspath(output_dir))):
        os.makedirs(output_dir, exist_ok=True)
    try:
        result = reconstruct(request)
        print(MARKER + json.dumps(result, ensure_ascii=False))
        return 0 if result.get('ok') else 1
    except Exception as exc:  # noqa: BLE001 - 顶层失败要给出结构化错误与建议
        message = '图纸重建失败：' + str(exc)
        suggestion = '先确认输入是矢量图纸（DXF/DWG/PDF）且 Python 环境含 ezdxf / cadquery / OCP；'
        if '校准' in message or '单位' in message:
            suggestion += '扫描件/图片请改走 image_cad_ocr + image_cad_to_3d。'
        print(MARKER + json.dumps({'ok': False, 'error': message, 'suggestion': suggestion,
                                   'trace': traceback.format_exc(limit=4)}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
