"""
折弯钣金件重建桥（插件内置；sheetmetal_core/ 为 vendored 的已验证实现）。

用途：DWG/DXF 图纸若是 C/L/U/Z 形折弯钣金件，由本桥直接重建（不经过通用 IR 核心），
在 drawing_reconstruct 中作为「高置信候选」优先使用；失败/低置信时回退通用核心。

契约：

python3 sheetmetal_bridge.py --input X.dwg|X.dxf --outdir <dir> [--title-thickness 1.0]
stdout 最后一行：FABBOX_SHEETMETAL_RESULT {json}

- 成功：ok=true + 归一化后的 cad-recon/v1（needsReview 由自检结果决定）；
- 失败：ok=false + error（退出码 1），由调用方回退通用核心；
- DWG 的 ODA 转换复用插件既有 dwg_convert.py，避免再写一套路径解析
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback

MARKER = 'FABBOX_SHEETMETAL_RESULT '
HERE = os.path.dirname(os.path.abspath(__file__))
CORE_DIR = os.path.join(HERE, 'sheetmetal_core')
CORE_SCRIPT = os.path.join(CORE_DIR, 'reconstruct_sheetmetal.py')


def emit(payload):
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def tail(text, limit=800):
    return ' | '.join(str(text or '').strip().splitlines()[-6:])[:limit]


def load_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def save_json(path, payload):
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
        handle.write('\n')


def resolve_file(value, out_dir):
    """
    把核心产物里的相对路径解析成真实文件；不存在返回 None
    """
    if not isinstance(value, str) or value == '':
        return None
    for candidate in (value, os.path.join(out_dir, value), os.path.join(out_dir, os.path.basename(value))):
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return None


def normalize(recon, out_dir):
    """
    把 sheetmetal_core 的 recon.json 归一化成 drawing_reconstruct 需要的形状
    """
    verification = recon.get('verification') or {}
    views_in = verification.get('views') or {}
    views_out = {}
    overlays = {}
    for role, info in views_in.items():
        if not isinstance(info, dict):
            continue
        views_out[role] = {
            'ok': True,
            'role': info.get('viewRole') or role,
            'iou': info.get('lineIoU'),
            'iouSilhouette': info.get('silhouetteIoU'),
            'lineF1': info.get('lineF1'),
            'drawingCoverage': info.get('drawingCoverage'),
            'modelCoverage': info.get('modelCoverage'),
        }
        overlay = resolve_file(info.get('overlay'), out_dir)
        if overlay:
            views_out[role]['overlay'] = overlay
            overlays[role] = overlay
    files_in = recon.get('files') or {}
    files = {}
    for key in ('step', 'stl', 'png'):
        found = resolve_file(files_in.get(key), out_dir)
        if found:
            files[key] = found
    if not files.get('overlay'):
        for role in ('front', 'top', 'left'):
            overlay = resolve_file((files_in.get('overlays') or {}).get(role), out_dir)
            if overlay:
                files['overlay'] = overlay
                overlays.setdefault(role, overlay)
                break
    if not files.get('overlay'):
        for name in sorted(os.listdir(out_dir)):
            if name.startswith('overlay') and name.endswith('.png'):
                files['overlay'] = os.path.join(out_dir, name)
                break

    expected = recon.get('expected') or {}
    holes = 0
    for key in ('webOpenings', 'webHoles', 'flangeHolesTop', 'flangeHolesBottom'):
        try:
            holes += int(expected.get(key) or 0)
        except (TypeError, ValueError):
            pass
    geometry = recon.get('geometry') or {}
    geometry = dict(geometry)
    geometry['holeCount'] = holes if holes else geometry.get('holeCount')

    checks = recon.get('checks') or []
    failed = [item for item in checks if not item.get('ok')]
    needs_review = bool(recon.get('needsReview'))
    if failed:
        needs_review = True
    review_reasons = list(recon.get('reviewReasons') or [])
    for item in failed:
        reason = '自检未通过：%s（%s）' % (item.get('name'), item.get('detail') or '')
        if reason not in review_reasons:
            review_reasons.append(reason)
    if needs_review and not review_reasons:
        review_reasons.append('折弯钣金重建存在未通过的自检项，交付前必须人工确认')
    verification['views'] = views_out
    verification['overlays'] = overlays
    verification['holeSummary'] = {'count': holes}
    return {
        'schema': 'cad-recon/v1',
        'strategy': 'section_sweep',
        'params': recon.get('params') or {},
        'files': files,
        'geometry': geometry,
        'verification': verification,
        'checks': checks,
        'assumptions': list(recon.get('assumptions') or []) + list(recon.get('warnings') or []),
        'reviewReasons': review_reasons,
        'needsReview': needs_review,
        'warnings': recon.get('warnings') or [],
        'error': None,
    }


def convert_dwg(source, work_dir):
    """
    优先用插件既有 ODA 转换；失败时返回 None，由 sheetmetal_core 自行尝试 LibreDWG
    """
    try:
        from dwg_convert import convert_with_oda
    except Exception:
        return None
    try:
        result = convert_with_oda(source, work_dir)
    except Exception:
        return None
    for key in ('path', 'dxf', 'output'):
        value = result.get(key) if isinstance(result, dict) else None
        if isinstance(value, str) and os.path.isfile(value):
            return value
    for name in os.listdir(work_dir):
        if name.lower().endswith('.dxf'):
            return os.path.join(work_dir, name)
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Fabbox 折弯钣金件重建桥')
    parser.add_argument('--input', required=True)
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--title-thickness', type=float, default=None)
    args, _unknown = parser.parse_known_args(argv)

    if not os.path.isfile(CORE_SCRIPT):
        emit({'ok': False, 'error': '插件缺少 sheetmetal_core/reconstruct_sheetmetal.py'})
        return 1
    out_dir = os.path.abspath(args.outdir)
    os.makedirs(out_dir, exist_ok=True)
    input_path = os.path.abspath(args.input)
    temp_dir = None
    if input_path.lower().endswith('.dwg'):
        temp_dir = tempfile.mkdtemp(prefix='fabbox-sheetmetal-')
        converted = convert_dwg(input_path, temp_dir)
        if converted:
            input_path = converted
    command = [sys.executable, CORE_SCRIPT, '--input', input_path, '--outdir', out_dir]
    if args.title_thickness is not None:
        command.extend(['--title-thickness', str(args.title_thickness)])
    try:
        run = subprocess.run(command, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        emit({'ok': False, 'error': '折弯钣金重建超时（300 秒）'})
        return 1
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
    recon_path = os.path.join(out_dir, 'recon.json')
    if not os.path.isfile(recon_path):
        emit({'ok': False, 'error': '折弯钣金重建没有产出 recon.json：' + tail(run.stdout) + ' ' + tail(run.stderr)})
        return 1
    try:
        recon = load_json(recon_path)
    except (OSError, ValueError) as exc:
        emit({'ok': False, 'error': '折弯钣金 recon.json 不可读：' + str(exc)})
        return 1
    normalized = normalize(recon, out_dir)
    if not normalized['files'].get('step'):
        emit({'ok': False, 'error': '折弯钣金重建没有产出台 STEP（%s）' % (recon.get('error') or '未知原因')})
        return 1
    save_json(recon_path, normalized)
    emit({
        'ok': True,
        'recon': recon_path,
        'strategy': normalized['strategy'],
        'files': normalized['files'],
        'geometry': normalized['geometry'],
        'verification': normalized['verification'],
        'checks': normalized['checks'],
        'assumptions': normalized['assumptions'],
        'reviewReasons': normalized['reviewReasons'],
        'needsReview': normalized['needsReview'],
        'error': None,
    })
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        emit({'ok': False, 'error': '折弯钣金桥异常：' + traceback.format_exc(limit=4)[:1200]})
        sys.exit(1)
