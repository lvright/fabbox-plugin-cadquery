"""
确定性重建核心桥（插件内置；recon_core/ 为 vendored 的 lab 重建核心）。

输入输出遵循 cad-ir/v1，供 host/drawing/drawing_reconstruct.py 调用：

python3 recon_core_bridge.py --ir <cad-ir.json> --outdir <dir>         [--strategy auto|profile_extrude|multi_view|section_sweep|revolve]         [--thickness <mm>] [--name <name>]

- 调用本目录 recon_core/reconstruct.py（多视图布尔 / 剖面扫掠 / 轮廓拉伸 / 回转 / 薄壁）
生成 STEP/STL/PNG + 重投影 overlay + recon.json；
- stdout 最后一行 `FABBOX_RECON_CORE_RESULT {json}`；失败也返回结果行并以非 0 退出；
- 显式 thickness 与核心实测 bbox 最小边不一致时写入 reviewReasons（不静默忽略用户约束）。

recon_core/ 的来源与许可：从 cad-ai-lab 验证过的流水线 vendored 而来，只依赖
DXF 解析库/PDF 解析库/几何内核/numpy（与插件既有 Python 依赖一致），不访问网络、不写工作区外路径
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import traceback

MARKER = 'FABBOX_RECON_CORE_RESULT '
CORE_MARKER = 'CORE_RECON_RESULT '
HERE = os.path.dirname(os.path.abspath(__file__))
CORE_DIR = os.path.join(HERE, 'recon_core')
CORE_SCRIPT = os.path.join(CORE_DIR, 'reconstruct.py')
STRATEGY_MAP = {
    '': 'auto',
    'auto': 'auto',
    'multi_view': 'multi_view_boolean',
    'multi_view_boolean': 'multi_view_boolean',
    'profile_extrude': 'profile_extrude',
    'section_sweep': 'section_sweep',
    'hollow_profile': 'hollow_profile',
    'revolve': 'revolve',
}


def emit(payload):
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def parse_last_json(stdout, marker):
    for line in reversed(String(stdout).splitlines()):
        line = line.strip()
        if line.startswith(marker):
            try:
                return json.loads(line[len(marker):])
            except ValueError:
                return None
    return None


def String(value):
    return '' if value is None else str(value)


def load_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def save_json(path, payload):
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
        handle.write('\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Fabbox 确定性重建核心桥')
    parser.add_argument('--ir', required=True)
    parser.add_argument('--outdir', required=True)
    parser.add_argument('--strategy', default='auto')
    parser.add_argument('--thickness', type=float, default=None)
    parser.add_argument('--name', default='part')
    args, _unknown = parser.parse_known_args(argv)

    if not os.path.isfile(CORE_SCRIPT):
        emit({'ok': False, 'error': '插件缺少重建核心 recon_core/reconstruct.py'})
        return 1
    strategy = STRATEGY_MAP.get(String(args.strategy).strip(), 'auto')
    command = [sys.executable, CORE_SCRIPT, '--ir', args.ir, '--outdir', args.outdir,
               '--strategy', strategy]
    env = dict(os.environ)
    env.setdefault('MPLCONFIGDIR', os.path.join(tempfile.gettempdir(), 'fabbox-mpl'))
    try:
        run = subprocess.run(command, capture_output=True, text=True, timeout=900, env=env)
    except subprocess.TimeoutExpired:
        emit({'ok': False, 'error': '重建核心超时（900 秒）'})
        return 1
    core_result = parse_last_json(run.stdout, CORE_MARKER)
    recon_path = os.path.join(args.outdir, 'recon.json')
    if core_result is None or not os.path.isfile(recon_path):
        detail = String(run.stderr).strip().splitlines()[-6:]
        emit({'ok': False, 'error': '重建核心没有产出 recon.json：' + ' | '.join(detail)[:800]})
        return 1
    try:
        recon = load_json(recon_path)
    except (OSError, ValueError) as exc:
        emit({'ok': False, 'error': '重建结果 recon.json 不可读：' + str(exc)})
        return 1

    geometry = recon.setdefault('geometry', {})
    verification = recon.setdefault('verification', {})
    hole_summary = verification.get('holeSummary') or {}
    if geometry.get('holeCount') is None and hole_summary.get('count') is not None:
        geometry['holeCount'] = hole_summary['count']
    if recon.get('needsReview') is None:
        recon['needsReview'] = True
    review_reasons = recon.setdefault('reviewReasons', [])
    assumptions = recon.setdefault('assumptions', [])
    files = recon.setdefault('files', {})
    if not isinstance(files, dict):
        files = {}
        recon['files'] = files
    overlays = []
    for value in (verification.get('overlays') or {}).values():
        if isinstance(value, str) and os.path.isfile(value):
            overlays.append(value)
    for view_info in (verification.get('views') or {}).values():
        if isinstance(view_info, dict) and isinstance(view_info.get('overlay'), str) and os.path.isfile(view_info['overlay']):
            overlays.append(view_info['overlay'])
    if overlays and not files.get('overlay'):
        files['overlay'] = overlays[0]
    if geometry.get('holeCount') is None and isinstance(verification.get('holeSummary'), dict):
        geometry['holeCount'] = verification['holeSummary'].get('count')

    # 显式板厚是用户的硬约束：核心未按它建模时必须暴露差异，不能静默忽略。
    if args.thickness is not None and geometry.get('bboxMm'):
        try:
            measured = min(abs(float(value)) for value in geometry['bboxMm'] if abs(float(value)) > 1e-9)
        except (TypeError, ValueError):
            measured = None
        if measured is not None and abs(measured - args.thickness) > 0.5:
            note = '用户给定板厚 %.3f mm 与重建实测 bbox 最小边 %.3f mm 不一致（核心按图纸推断建模）' % (args.thickness, measured)
            review_reasons.append(note)
            recon['needsReview'] = True

    try:
        save_json(recon_path, recon)
    except OSError:
        pass
    if core_result.get('error'):
        emit({'ok': False, 'error': String(core_result['error'])})
        return 1
    emit({
        'ok': True,
        'recon': recon_path,
        'strategy': recon.get('strategy'),
        'files': recon.get('files') or {},
        'geometry': geometry,
        'verification': verification,
        'checks': recon.get('checks') or [],
        'assumptions': assumptions,
        'reviewReasons': review_reasons,
        'needsReview': bool(recon.get('needsReview')),
        'error': recon.get('error'),
    })
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        emit({'ok': False, 'error': '重建核心桥异常：' + traceback.format_exc(limit=4)[:1200]})
        sys.exit(1)
