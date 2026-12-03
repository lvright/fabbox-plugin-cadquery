import json
import os
import sys
import traceback

request = json.load(open(sys.argv[1], 'r', encoding='utf-8'))
outdir = request['outDir']
name = request['name']
formats = request['formats']

import cadquery as cq
from cadquery import exporters


def tail_message(text):
    return ' | '.join(str(text).strip().splitlines()[-3:])[:300]


namespace = {'cq': cq, 'cadquery': cq, 'exporters': exporters, '__name__': 'fabbox_cadquery_model'}
try:
    exec(compile(request['script'], '<agent-cadquery-model>', 'exec'), namespace)
except Exception:
    print('FABBOX_CADQUERY_RESULT ' + json.dumps({
        'ok': False,
        'error': 'CADQuery 模型脚本执行失败：\n' + traceback.format_exc(limit=8),
        'files': [],
        'errors': [],
        'meta': {},
    }, ensure_ascii=False))
    sys.exit(0)

result = namespace.get('result')
if result is None:
    print('FABBOX_CADQUERY_RESULT ' + json.dumps({
        'ok': False,
        'error': '模型脚本执行完成但没有找到 result 变量。请把最终 Workplane / Shape / Assembly 赋给 result。',
        'files': [],
        'errors': [],
        'meta': {},
    }, ensure_ascii=False))
    sys.exit(0)


def as_shape(value):
    try:
        if isinstance(value, cq.Workplane):
            return value.val()
        if isinstance(value, cq.Assembly):
            try:
                return value.toCompound()
            except Exception:
                return None
        return value
    except Exception:
        return None


checks = {'kind': 'unknown', 'valid': None, 'volume': None, 'solids': 0}
if isinstance(result, cq.Assembly):
    checks['kind'] = 'assembly'
elif isinstance(result, cq.Workplane):
    checks['kind'] = 'workplane'
elif isinstance(result, cq.Shape):
    checks['kind'] = 'shape'
else:
    print('FABBOX_CADQUERY_RESULT ' + json.dumps({
        'ok': False,
        'error': 'result 类型不支持：' + type(result).__name__
                 + '。请把 Workplane / Shape / Assembly 赋给 result（不要赋字符串或列表）。',
        'files': [],
        'errors': [],
        'meta': {'checks': checks},
    }, ensure_ascii=False))
    sys.exit(0)

shape = as_shape(result)
meta = {'checks': checks}
try:
    if shape is not None:
        box = shape.BoundingBox()
        meta['bbox'] = {'x': round(box.xlen, 3), 'y': round(box.ylen, 3), 'z': round(box.zlen, 3)}
        try:
            meta['volume'] = round(shape.Volume(), 3)
            checks['volume'] = meta['volume']
        except Exception:
            pass
        try:
            checks['valid'] = bool(shape.isValid())
        except Exception:
            checks['valid'] = None
        try:
            checks['solids'] = len(shape.Solids())
        except Exception:
            checks['solids'] = 1
except Exception:
    pass

needs_solid = any(str(fmt).lower() not in ('dxf', 'svg') for fmt in formats)
if shape is not None and needs_solid and checks['valid'] is False:
    # 失败前先做一次 几何内核 修复；修复后仍无体积的，由下面的检查拒绝。
    try:
        repaired = shape.fix()
        if repaired is not None:
            shape = repaired
            checks['valid'] = bool(shape.isValid())
            try:
                checks['volume'] = round(float(shape.Volume()), 3)
                meta['volume'] = checks['volume']
            except Exception:
                pass
            try:
                box = shape.BoundingBox()
                meta['bbox'] = {'x': round(box.xlen, 3), 'y': round(box.ylen, 3), 'z': round(box.zlen, 3)}
            except Exception:
                pass
            checks['fixed'] = True
    except Exception:
        pass

if shape is not None and needs_solid:
    if checks['valid'] is False:
        print('FABBOX_CADQUERY_RESULT ' + json.dumps({
            'ok': False,
            'error': '生成的实体未通过 BRepCheck 校验（可能是自交布尔、零厚度或退化面）。'
                     '请检查建模步骤后重试。',
            'files': [],
            'errors': [],
            'meta': meta,
        }, ensure_ascii=False))
        sys.exit(0)
    if checks['volume'] is not None and checks['volume'] <= 0:
        print('FABBOX_CADQUERY_RESULT ' + json.dumps({
            'ok': False,
            'error': '生成的实体体积为 0（可能自交、零厚度或错误布尔）。请修正模型后重试。',
            'files': [],
            'errors': [],
            'meta': meta,
        }, ensure_ascii=False))
        sys.exit(0)


def export_result(value, extension, target):
    """
    装配体需要单独的 STEP writer；STL/DXF/SVG 导出摊平后的 compound
    """
    if isinstance(value, cq.Assembly):
        if extension in ('step', 'stp'):
            value.save(target)
            return
        value = value.toCompound()
    exporters.export(value, target)


def render_png(value, target, size=1024):
    """
    等轴测着色预览。

    用 PIL + numpy 的小型画家算法光栅器，而不是 matplotlib 3D：matplotlib 按多边形排序会
    遮住通孔与圆角，这个渲染器能产出准确、确定性的缩略图
    """
    if shape is None:
        raise RuntimeError('无法从 result 推导 3D 形状，无法渲染预览图')
    import numpy as np
    from PIL import Image, ImageDraw
    vertices, triangles = shape.tessellate(0.2)
    if not triangles:
        raise RuntimeError('result 不是 3D 实体，无法渲染预览图')
    points = np.array([[v.x, v.y, v.z] for v in vertices], dtype=float)
    faces = np.array(triangles, dtype=int)
    center = (points.min(axis=0) + points.max(axis=0)) / 2.0
    points = points - center
    span = float((points.max(axis=0) - points.min(axis=0)).max())
    if span <= 0:
        raise RuntimeError('result 没有可渲染的尺寸')
    scale = (size * 0.72) / span
    elevation = np.radians(30.0)
    azimuth = np.radians(-52.0)
    eye = np.array([np.cos(elevation) * np.cos(azimuth), np.cos(elevation) * np.sin(azimuth), np.sin(elevation)])
    forward = -eye / np.linalg.norm(eye)
    up_world = np.array([0.0, 0.0, 1.0])
    right = np.cross(forward, up_world)
    right = right / np.linalg.norm(right)
    up = np.cross(right, forward)
    depth = points @ forward
    screen_x = points @ right
    screen_y = points @ up
    light = np.array([0.38, -0.5, 0.78])
    light = light / np.linalg.norm(light)
    triangles3d = points[faces]
    normals = np.cross(triangles3d[:, 1] - triangles3d[:, 0], triangles3d[:, 2] - triangles3d[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    lengths[lengths == 0] = 1.0
    normals = normals / lengths[:, None]
    shade = 0.55 + 0.45 * np.abs(normals @ light)
    base = np.array([79.0, 131.0, 241.0])
    colors = np.clip(base[None, :] * shade[:, None] + 38.0 * (1.0 - shade[:, None]), 0, 255).astype(np.uint8)
    face_depth = depth[faces].mean(axis=1)
    order = np.argsort(face_depth)
    image = Image.new('RGB', (size, size), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    center_px = size / 2.0
    for index in order:
        face = faces[index]
        polygon = [(center_px + screen_x[vertex] * scale, center_px - screen_y[vertex] * scale) for vertex in face]
        draw.polygon(polygon, fill=tuple(int(channel) for channel in colors[index]))
    image.save(target, format='PNG')


files = []
errors = []
for fmt in formats:
    extension = str(fmt).lower().strip('.')
    target = os.path.join(outdir, name + '.' + extension)
    try:
        if extension == 'png':
            render_png(result, target)
        else:
            export_result(result, extension, target)
        if os.path.isfile(target) and os.path.getsize(target) > 0:
            files.append({'format': extension, 'path': target, 'bytes': os.path.getsize(target)})
        else:
            errors.append(extension + ': 导出命令执行了但没有生成文件')
    except Exception:
        errors.append(extension + ': ' + tail_message(traceback.format_exc(limit=3)))

bbox = meta.get('bbox') if isinstance(meta, dict) else None
is_flat = isinstance(bbox, dict) and abs(float(bbox.get('z', 1))) < 0.01
print('FABBOX_CADQUERY_RESULT ' + json.dumps({
    'ok': len(files) > 0,
    'files': files,
    'errors': errors,
    'meta': meta,
    'kind': '2d' if is_flat else '3d',
}, ensure_ascii=False))
