"""
CAD-IR v1 读写与校验的共享工具（Lead 维护；其他模块只读使用，不修改本文件）
"""
import json
import math
import os


def load_ir(path):
    with open(path, 'r', encoding='utf-8') as handle:
        data = json.load(handle)
    problems = validate_ir(data)
    if problems:
        raise ValueError('IR 校验失败：' + '；'.join(problems[:6]))
    return data


def validate_ir(data):
    problems = []
    if not isinstance(data, dict):
        return ['顶层不是对象']
    if data.get('schema') != 'cad-ir/v1':
        problems.append('schema 不是 cad-ir/v1')
    views = data.get('views')
    if not isinstance(views, list) or not views:
        problems.append('views 为空')
        return problems
    for index, view in enumerate(views):
        prefix = 'views[%d]' % index
        bbox = view.get('bboxMm')
        if not (isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox)):
            problems.append(prefix + '.bboxMm 非法')
        for key in ('segments', 'circles', 'loops', 'texts', 'dimensions'):
            if key in view and not isinstance(view[key], list):
                problems.append(prefix + '.' + key + ' 不是数组')
        for seg in view.get('segments') or []:
            if not (isinstance(seg, list) and len(seg) == 4 and all(isinstance(v, (int, float)) for v in seg)):
                problems.append(prefix + '.segments 元素非法')
                break
        for loop in view.get('loops') or []:
            pts = loop.get('points') if isinstance(loop, dict) else None
            if not (isinstance(pts, list) and len(pts) >= 3):
                problems.append(prefix + '.loops 元素非法')
                break
    return problems


def view_bbox(view):
    return [float(v) for v in view.get('bboxMm') or [0, 0, 0, 0]]


def view_size(view):
    bbox = view_bbox(view)
    return abs(bbox[2] - bbox[0]), abs(bbox[3] - bbox[1])


def loops_of(view, kind=None):
    result = []
    for loop in view.get('loops') or []:
        if not isinstance(loop, dict):
            continue
        if kind is not None and loop.get('kind') != kind:
            continue
        points = loop.get('points') or []
        if len(points) >= 3:
            result.append(loop)
    return result


def loop_area(points):
    total = 0.0
    count = len(points)
    for index in range(count):
        x1, y1 = points[index][0], points[index][1]
        x2, y2 = points[(index + 1) % count][0], points[(index + 1) % count][1]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def polygon_bbox(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def find_views(ir, roles=None):
    views = ir.get('views') or []
    if roles is None:
        return views
    wanted = set(roles)
    return [view for view in views if view.get('role') in wanted]


def write_json(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
        handle.write('\n')


def emit(marker, payload):
    print(marker + ' ' + json.dumps(payload, ensure_ascii=False))


def numeric(value, fallback=0.0):
    try:
        number = float(value)
        return number if math.isfinite(number) else fallback
    except (TypeError, ValueError):
        return fallback
