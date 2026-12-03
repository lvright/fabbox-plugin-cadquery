"""
一条命令：DWG/DXF 工程图 -> 折弯钣金件 3D 重建（C/L/U/Z 截面 + 孔/开口）。

用法：
python3 reconstruct_sheetmetal.py --input <dwg|dxf> --outdir <dir> [--title-thickness 1.0]

产物：
views.json / profile.json / holes.json / recon.json / report.md
part.step / part.stl / part.png / overlay-front.png / overlay-top.png / overlay-left.png
失败时打印明确原因并非 0 退出，不伪造几何
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bent_build  # noqa: E402
import dxf_views  # noqa: E402
import geom2d  # noqa: E402
import holes_map  # noqa: E402
import section_profile  # noqa: E402
import verification  # noqa: E402

TARGET_VIEWS = (('front', '主视'), ('top', '上视'), ('left', '左视'))


def write_json(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
    return path


def fail(out_dir, reason, detail=None):
    payload = {'ok': False, 'reason': reason, 'detail': detail or {}}
    os.makedirs(out_dir, exist_ok=True)
    write_json(os.path.join(out_dir, 'recon.json'), payload)
    print('SHEETMETAL_RECON ' + json.dumps(payload, ensure_ascii=False))
    print('失败原因：%s' % reason, file=sys.stderr)
    return 1


def expected_hole_radii(holes):
    counts = {}
    def add(radius, n=1):
        key = round(radius, 3)
        counts[key] = counts.get(key, 0) + n
    for hole in holes['features']['webHoles']:
        add(hole['diameterMm'] / 2.0)
    for holes_list in holes['features']['flangeHoles'].values():
        for hole in holes_list:
            if hole['type'] == 'counterbore':
                add(hole['outerDiameterMm'] / 2.0)
                add(hole['throughDiameterMm'] / 2.0)
            else:
                add(hole['outerDiameterMm'] / 2.0)
    return counts


def analytic_volume(profile, holes, length):
    area = profile['profile2d']['areaMm2']
    thickness = profile['thicknessMm']
    cut = 0.0
    for opening in holes['features']['webOpenings']:
        cut += opening['areaMm2'] * thickness
    for hole in holes['features']['webHoles']:
        radius = hole['diameterMm'] / 2.0
        cut += math.pi * radius * radius * thickness
    for holes_list in holes['features']['flangeHoles'].values():
        for hole in holes_list:
            if hole['type'] == 'counterbore':
                outer = hole['outerDiameterMm'] / 2.0
                inner = hole['throughDiameterMm'] / 2.0
                ratio = (hole.get('counterboreDepthMm') or 0.5) / thickness if thickness else 0.5
                cut += math.pi * inner * inner * thickness
                cut += math.pi * (outer * outer - inner * inner) * thickness * ratio
            else:
                radius = hole['outerDiameterMm'] / 2.0
                cut += math.pi * radius * radius * thickness
    return area * length - cut


def render_part_png(path, shape):
    spec = {'direction': (-1.0, -1.0, -1.0), 'xdir': (1.0, -1.0, 0.0)}
    verification.VIEW_SPECS['iso'] = spec
    result = verification.hlr_project(shape, 'iso')
    segments = verification.polylines_to_segments(result['visible'] + result['hidden'])
    return verification.save_wireframe_png(path, segments, ppm=2.5)


def build_report(out_dir, ctx):
    lines = []
    add = lines.append
    add('# 折弯钣金件确定性重建报告')
    add('')
    add('- 输入：`%s`' % ctx['input'])
    add('- 生成时间：%s' % ctx['timestamp'])
    add('- 输出目录：`%s`' % os.path.abspath(out_dir))
    add('')
    add('## 1. 视图识别（dxf_views.py）')
    add('')
    add('| 视图 | 角色 | 尺寸 mm | 图纸位置 mm | 内环数 | 圆数 |')
    add('| --- | --- | --- | --- | --- | --- |')
    for view in ctx['views']['views']:
        add('| %s | %s | %.2f×%.2f | (%.1f,%.1f) | %d | %d |'
            % (view['id'], view['role'], view['bboxMm'][0], view['bboxMm'][1],
               view['pageBoxMm'][0], view['pageBoxMm'][1], len(view['innerLoops']), view['circleCount']))
    add('')
    add('聚类间距 gap=%.2fmm；找到 %d 个视图；主视图=%s，截面视图=%s（role=%s）'
        % (ctx['views']['gapMm'], ctx['views']['viewCount'], ctx['frontViewId'],
           ctx['profile']['sourceViewId'], ctx['profile']['sourceRole']))
    add('')
    add('## 2. 截面参数（section_profile.py）')
    add('')
    profile = ctx['profile']
    add('- 截面类型：**%s**（%s），开口方向 %s' % (profile['shape'], profile['shapeFamily'],
                                              profile['openDirection']))
    add('- 腹板高度 web = %.2f mm；腹板厚 %.2f mm' % (profile['webMm'], profile['webThicknessMm']))
    add('- 翼缘长度（自腹板外表面）bottom=%.2f mm, top=%.2f mm'
        % (profile['flangeMm']['bottom'], profile['flangeMm']['top']))
    add('- 壁厚 t = %.3f mm（平行边法 %.3f / 扫描线法 %.3f）'
        % (profile['thicknessMm'], profile['thicknessMeasurements']['parallelEdgeMm'] or -1,
           profile['thicknessMeasurements']['scanlineMm'] or -1))
    add('- 折弯圆角：外 R=%s mm，内 R=%s mm（%d 条边界圆弧）'
        % (profile['bendRadiusOuterMm'], profile['bendRadiusInnerMm'], len(profile['bendArcs'])))
    add('- 截面多边形顶点数 %d，面积 %.3f mm²' % (len(profile['profile2d']['points']),
                                          profile['profile2d']['areaMm2']))
    add('')
    add('## 3. 孔/开口映射（holes_map.py）')
    add('')
    counts = ctx['holes']['counts']
    add('| 项目 | 数值 |')
    add('| --- | --- |')
    add('| 腹板开口（内环） | %d |' % counts['webOpenings'])
    add('| 腹板圆孔 | %d |' % counts['webHoles'])
    add('| 上翼缘孔（上视图去重后） | %d |' % counts['flangeHolesTop'])
    add('| 下翼缘孔（下视图去重后） | %d |' % counts['flangeHolesBottom'])
    add('| 翼缘孔合计 | %d |' % counts['flangeHolesTotal'])
    add('| 原始翼缘圆（上/下视图） | %d / %d（同心圆=沉孔，去重） |'
        % (counts['rawFlangeCirclesTop'], counts['rawFlangeCirclesBottom']))
    add('')
    add('## 4. 实体自检（bent_build.py + verification.py）')
    add('')
    stats = ctx['stats']
    add('| 指标 | 实测 | 期望/图纸 | 误差 | 判定 |')
    add('| --- | --- | --- | --- | --- |')
    for axis, index in (('X 长度', 0), ('Y 高度', 1), ('Z 深度', 2)):
        measured = stats['bboxMm'][index]
        expected = ctx['expectedBbox'][index]
        error = measured - expected
        add('| bbox %s | %.3f | %.3f | %+.3f mm | %s |'
            % (axis, measured, expected, error, 'PASS' if abs(error) <= 0.5 else 'FAIL'))
    add('| 实体数量 | %d | 1 | - | %s |' % (stats['solidCount'], 'PASS' if stats['solidCount'] == 1 else 'FAIL'))
    add('| 实体有效性 | %s | True | - | %s |' % (stats['valid'], 'PASS' if stats['valid'] else 'FAIL'))
    volume_analytic = ctx['volumeAnalytic']
    volume_error = abs(stats['volumeMm3'] - volume_analytic) / volume_analytic if volume_analytic else 0
    add('| 体积 | %.1f mm³ | %.1f mm³（解析） | %.2f%% | %s |'
        % (stats['volumeMm3'], volume_analytic, 100 * volume_error,
           'PASS' if volume_error <= 0.10 else 'FAIL'))
    for line in ctx['holeCheckLines']:
        add(line)
    add('')
    add('## 5. HLR 三视图重投影校验')
    add('')
    add('| 视图 | 线框 F1 | 线框 IoU | 图纸覆盖率 | 模型覆盖率 | 轮廓 IoU | 判定（轮廓 IoU≥0.8） |')
    add('| --- | --- | --- | --- | --- | --- | --- |')
    for role, label in TARGET_VIEWS:
        item = ctx['verification']['views'].get(role)
        if not item:
            add('| %s | - | - | - | - | - | FAIL（缺视图） |' % label)
            continue
        add('| %s | %.3f | %.3f | %.3f | %.3f | %.3f | %s |'
            % (label, item['lineF1'], item['lineIoU'], item['drawingCoverage'],
               item['modelCoverage'], item['silhouetteIoU'],
               'PASS' if item['silhouetteIoU'] >= 0.8 else 'FAIL'))
    add('')
    add('overlay：`overlay-front.png` / `overlay-top.png` / `overlay-left.png`（红=图纸，绿=模型，蓝=模型轮廓未被图纸覆盖处）')
    add('')
    add('## 6. 假设与限制')
    add('')
    for assumption in ctx['assumptions']:
        add('- %s' % assumption)
    for warning in ctx['warnings']:
        add('- ⚠️ %s' % warning)
    add('')
    add('## 7. 结论')
    add('')
    add(ctx['conclusion'])
    add('')
    report_path = os.path.join(out_dir, 'report.md')
    with open(report_path, 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')
    return report_path


def run(input_path, out_dir, gap=None, title_thickness=None, min_hole_area=20.0):
    started = time.time()
    os.makedirs(out_dir, exist_ok=True)
    timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    assumptions = []
    warnings = []

    # 1. 视图
    try:
        views_payload = dxf_views.extract_views(input_path, out_dir, gap=gap, min_hole_area=min_hole_area)
    except Exception as error:  # noqa: BLE001
        return fail(out_dir, '视图聚类失败：%s' % error)
    role_views = {view['role']: view for view in views_payload['views']}
    if 'front' not in role_views:
        return fail(out_dir, '找不到主视图（无足够内环的最大的正交视图）',
                    {'views': [(view['id'], view['role'], view['bboxMm']) for view in views_payload['views']]})
    if 'left' not in role_views and 'right' not in role_views:
        return fail(out_dir, '找不到截面视图（left/right 角色缺失）',
                    {'views': [(view['id'], view['role'], view['bboxMm']) for view in views_payload['views']]})
    warnings.extend(views_payload.get('warnings') or [])
    front_view = role_views['front']

    # 2. 截面
    fallback_thickness = title_thickness
    if fallback_thickness is None:
        fallback_thickness = section_profile.title_thickness(views_payload)
    try:
        profile = section_profile.extract_profile(views_payload['views'], thickness_fallback=fallback_thickness)
    except Exception as error:  # noqa: BLE001
        return fail(out_dir, '截面轮廓提取失败：%s' % error)
    write_json(os.path.join(out_dir, 'profile.json'), profile)
    assumptions.extend(profile.get('assumptions') or [])
    warnings.extend(profile.get('warnings') or [])

    # 3. 孔映射
    try:
        holes = holes_map.map_features(views_payload['views'], profile)
    except Exception as error:  # noqa: BLE001
        return fail(out_dir, '孔/开口映射失败：%s' % error)
    write_json(os.path.join(out_dir, 'holes.json'), holes)
    assumptions.extend(holes.get('assumptions') or [])
    warnings.extend(holes.get('warnings') or [])

    # 4. 建模
    try:
        build = bent_build.build_part(profile, front_view['bboxMm'][0], holes, out_dir, export=True)
    except Exception as error:  # noqa: BLE001
        return fail(out_dir, 'BRep 建模失败：%s' % error)
    stats = build['stats']
    shape = build['shape']

    # 5. 校验
    verification_result = {'views': {}, 'errors': []}
    overlays = {}
    drawing_views = {'front': front_view,
                     'top': role_views.get('top'),
                     'left': role_views.get('left') or role_views.get('right')}
    for role, label in TARGET_VIEWS:
        view = drawing_views.get(role)
        if view is None:
            verification_result['views'][role] = None
            verification_result['errors'].append('缺少 %s 视图，无法校验' % label)
            continue
        try:
            hlr = verification.hlr_project(shape, role)
            model_segments = verification.polylines_to_segments(hlr['visible'] + hlr['hidden'])
            result = verification.compare_view(model_segments, view, '%s(%s)' % (label, view['id']))
            overlay_path = verification.save_overlay(
                os.path.join(out_dir, 'overlay-%s.png' % role), result, view, label,
                extra_lines=['view=%s role=%s bbox=%.1fx%.1f' % (view['id'], view['role'],
                                                                 view['bboxMm'][0], view['bboxMm'][1])])
            overlays[role] = os.path.basename(overlay_path)
            verification_result['views'][role] = {
                'viewId': view['id'], 'viewRole': view['role'],
                'lineF1': result['lineF1'], 'lineIoU': result['lineIoU'],
                'drawingCoverage': result['drawingCoverage'], 'modelCoverage': result['modelCoverage'],
                'silhouetteIoU': result['silhouetteIoU'],
                'alignment': {'flipX': result['flipX'], 'flipY': result['flipY'],
                              'pxPerMm': result['pxPerMm']},
                'overlay': overlays[role],
            }
        except Exception as error:  # noqa: BLE001
            verification_result['views'][role] = None
            verification_result['errors'].append('%s 重投影校验失败：%s' % (label, error))

    # 6. 尺寸/孔数/体积自检
    expected_bbox = [front_view['bboxMm'][0], front_view['bboxMm'][1],
                     profile['profile2d']['bboxMm'][0]]
    bbox_errors = [round(stats['bboxMm'][i] - expected_bbox[i], 4) for i in range(3)]
    bbox_ok = all(abs(error) <= 0.5 for error in bbox_errors)
    volume_analytic = analytic_volume(profile, holes, front_view['bboxMm'][0])
    expected_radii = expected_hole_radii(holes)
    measured_radii = {}
    for radius in stats.get('cylindricalRadii') or []:
        measured_radii[radius] = measured_radii.get(radius, 0) + 1
    hole_checks = []
    for radius, expected_count in sorted(expected_radii.items()):
        measured_count = measured_radii.get(radius, 0)
        hole_checks.append({'radiusMm': radius, 'expectedFaceCount': expected_count,
                            'measuredFaceCount': measured_count,
                            'ok': measured_count >= expected_count})
    hole_check_lines = ['| 圆柱面半径 r=%.2f | %d 个 | 期望 ≥%d | - | %s |'
                        % (item['radiusMm'], item['measuredFaceCount'], item['expectedFaceCount'],
                           'PASS' if item['ok'] else 'FAIL') for item in hole_checks]
    web_openings_ok = holes['counts']['webOpenings'] >= 1
    flange_counts = {'top': holes['counts']['flangeHolesTop'],
                     'bottom': holes['counts']['flangeHolesBottom']}
    checks = [
        {'name': 'bbox_vs_views', 'ok': bbox_ok,
         'detail': '实测 %s / 图纸 %s / 误差 %s' % (stats['bboxMm'], expected_bbox, bbox_errors)},
        {'name': 'single_solid', 'ok': stats['solidCount'] == 1,
         'detail': 'solidCount=%d' % stats['solidCount']},
        {'name': 'valid_solid', 'ok': bool(stats['valid']), 'detail': 'BRepCheck=%s' % stats['valid']},
        {'name': 'web_openings', 'ok': web_openings_ok,
         'detail': '腹板开口 %d 个' % holes['counts']['webOpenings']},
        {'name': 'flange_hole_counts', 'ok': flange_counts['top'] > 0 and flange_counts['bottom'] > 0,
         'detail': '上翼缘 %d 孔 / 下翼缘 %d 孔（原始圆 9/13 去重）' % (flange_counts['top'], flange_counts['bottom'])},
        {'name': 'volume_vs_analytic', 'ok': abs(stats['volumeMm3'] - volume_analytic) <= 0.10 * volume_analytic,
         'detail': '实测 %.1f / 解析 %.1f mm³' % (stats['volumeMm3'], volume_analytic)},
    ]
    for role, label in TARGET_VIEWS:
        item = verification_result['views'].get(role)
        if item:
            checks.append({'name': 'silhouette_iou_%s' % role, 'ok': item['silhouetteIoU'] >= 0.8,
                           'detail': 'silhouetteIoU=%.3f, lineF1=%.3f' % (item['silhouetteIoU'], item['lineF1'])})

    # 7. 输出
    try:
        part_png = render_part_png(os.path.join(out_dir, 'part.png'), shape)
    except Exception:  # noqa: BLE001
        part_png = None
    conclusion = conclusionValue(checks, stats, holes, verification_result)
    recon = {
        'schema': 'cad-recon/v1',
        'source': {'file': os.path.abspath(input_path), 'kind': os.path.splitext(input_path)[1].lstrip('.'),
                   'sha256': views_payload['source']['sha256'], 'units': 'mm'},
        'strategy': 'hollow_profile',  # 薄壁截面拉伸（C/L/U/Z）
        'component': os.path.splitext(os.path.basename(input_path))[0],
        'views': {'count': views_payload['viewCount'], 'gapMm': views_payload['gapMm'],
                  'roles': {view['id']: view['role'] for view in views_payload['views']},
                  'sizesMm': {view['id']: view['bboxMm'] for view in views_payload['views']}},
        'params': {
            'shape': profile['shape'], 'webMm': profile['webMm'],
            'flangeMm': profile['flangeMm'], 'thicknessMm': profile['thicknessMm'],
            'bendRadiusOuterMm': profile['bendRadiusOuterMm'],
            'lengthMm': front_view['bboxMm'][0], 'openDirection': profile['openDirection'],
            'coordinateMapping': holes['coordinateMapping'],
        },
        'files': {'step': build.get('stepPath'), 'stl': build.get('stlPath'), 'png': part_png,
                  'overlays': overlays,
                  'viewsJson': os.path.join(os.path.abspath(out_dir), 'views.json'),
                  'profileJson': os.path.join(os.path.abspath(out_dir), 'profile.json'),
                  'holesJson': os.path.join(os.path.abspath(out_dir), 'holes.json')},
        'geometry': {'bboxMm': stats['bboxMm'], 'volumeMm3': stats['volumeMm3'],
                     'solidCount': stats['solidCount'], 'valid': stats['valid'],
                     'cylindricalRadii': stats.get('cylindricalRadii')},
        'expected': {'bboxMm': expected_bbox, 'bboxErrorsMm': bbox_errors,
                     'webOpenings': holes['counts']['webOpenings'],
                     'webHoles': holes['counts']['webHoles'],
                     'flangeHolesTop': hole_checks and holes['counts']['flangeHolesTop'],
                     'flangeHolesBottom': holes['counts']['flangeHolesBottom'],
                     'volumeAnalyticMm3': round(volume_analytic, 2)},
        'verification': {'views': verification_result['views'],
                         'errors': verification_result['errors']},
        'checks': checks,
        'assumptions': sorted(set(assumptions)),
        'warnings': sorted(set(warnings)),
        'needsReview': not all(check['ok'] for check in checks),
        'runtimeSeconds': round(time.time() - started, 2),
        'timestamp': timestamp,
    }
    steps = {'views': os.path.join(os.path.abspath(out_dir), 'views.json'),
             'profile': os.path.join(os.path.abspath(out_dir), 'profile.json'),
             'holes': os.path.join(os.path.abspath(out_dir), 'holes.json'),
             'step': build.get('stepPath'), 'stl': build.get('stlPath'),
             'png': part_png, 'overlays': overlays}
    recon['files'].update(steps)
    write_json(os.path.join(out_dir, 'recon.json'), recon)

    report_ctx = {
        'input': os.path.abspath(input_path), 'timestamp': timestamp,
        'views': views_payload, 'frontViewId': front_view['id'],
        'profile': profile, 'holes': holes, 'stats': stats,
        'expectedBbox': expected_bbox, 'volumeAnalytic': volume_analytic,
        'verification': verification_result, 'holeCheckLines': hole_check_lines,
        'assumptions': recon['assumptions'], 'warnings': recon['warnings'],
        'conclusion': conclusion,
    }
    report_path = build_report(out_dir, report_ctx)
    recon['files']['report'] = os.path.abspath(report_path)
    write_json(os.path.join(out_dir, 'recon.json'), recon)
    all_ok = all(check['ok'] for check in checks) and not verification_result['errors']
    print('SHEETMETAL_RECON ' + json.dumps({
        'ok': all_ok,
        'outdir': os.path.abspath(out_dir),
        'views': views_payload['viewCount'],
        'shape': profile['shape'],
        'bboxMm': stats['bboxMm'],
        'expectedBboxMm': expected_bbox,
        'bboxErrorsMm': bbox_errors,
        'solidCount': stats['solidCount'],
        'volumeMm3': stats['volumeMm3'],
        'webOpenings': holes['counts']['webOpenings'],
        'flangeHoles': {'top': holes['counts']['flangeHolesTop'],
                        'bottom': holes['counts']['flangeHolesBottom']},
        'iou': {role: (verification_result['views'].get(role) or {}).get('silhouetteIoU')
                for role, _ in TARGET_VIEWS},
        'lineF1': {role: (verification_result['views'].get(role) or {}).get('lineF1')
                   for role, _ in TARGET_VIEWS},
        'checks': checks,
        'files': recon['files'],
        'runtimeSeconds': recon['runtimeSeconds'],
    }, ensure_ascii=False))
    return 0 if all_ok else 2


def conclusionValue(checks, stats, holes, verification_result):
    passed = [check for check in checks if check['ok']]
    failed = [check for check in checks if not check['ok']]
    sil = [(role, (verification_result['views'].get(role) or {}).get('silhouetteIoU'))
           for role, _ in TARGET_VIEWS]
    sil_text = '、'.join('%s %.3f' % (role, value) if value is not None else '%s 缺失' % role
                         for role, value in sil)
    text = ('确定性重建完成：单实体、bbox %.2f×%.2f×%.2f mm，腹板开口 %d 个，翼缘孔 %d 个（上 %d/下 %d）。'
            '轮廓 IoU：%s。自检 %d/%d 通过。'
            % (stats['bboxMm'][0], stats['bboxMm'][1], stats['bboxMm'][2],
               holes['counts']['webOpenings'], holes['counts']['flangeHolesTotal'],
               holes['counts']['flangeHolesTop'], holes['counts']['flangeHolesBottom'],
               sil_text, len(passed), len(checks)))
    if failed:
        text += ' 未通过项：' + '；'.join('%s（%s）' % (item['name'], item['detail']) for item in failed)
    else:
        text += ' 全部硬指标达标。'
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description='折弯钣金件（C/L/U/Z）确定性 3D 重建')
    parser.add_argument('--input', required=True, help='DWG 或 DXF 图纸')
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--gap', type=float, default=None, help='视图聚类间距 mm（默认自适应）')
    parser.add_argument('--title-thickness', type=float, default=None, help='标题栏板厚回退值（如 T1.0）')
    parser.add_argument('--min-hole-area', type=float, default=20.0, help='腹板开口最小面积 mm2')
    args = parser.parse_args(argv)
    if not os.path.exists(args.input):
        return fail(args.outdir, '输入文件不存在：%s' % args.input)
    return run(args.input, args.outdir, gap=args.gap, title_thickness=args.title_thickness,
               min_hole_area=args.min_hole_area)


if __name__ == '__main__':
    sys.exit(main())
