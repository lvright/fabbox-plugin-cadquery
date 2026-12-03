"""
视图角色与配对推断（cad-ir/v1）。

目标：不依赖文字标签也能推断 front/top/right/left/section/iso，并给出：
- role / roleConfidence
- pairing：正视图 ↔ 俯视图（长对正）、正视图 ↔ 侧视图（高平齐）、俯视图 ↔ 侧视图（宽相等）
- 一致性检查：共享尺寸是否吻合（不吻合写 warning，供重建降级）

规则（按证据强度加权）：
1) 文字标签（主视/俯视/左视/右视/剖视/轴测…）      权重 0.95
2) 尺寸配对（front.w≈top.w, front.h≈side.h, top.h≈side.w）权重 0.75
3) 图纸布局（第三角/第一角：俯视在正视图上/下方，侧视在右/左侧）权重 0.6
4) 形状先验（面积最大/圆最多 → front；细长比 → top；含剖面线 → section；斜线多 → iso）
只做确定性计算，无随机
"""
from __future__ import annotations

import math

FRONT_LABEL = ('主视', '前视', 'front', 'front view', '主視')
TOP_LABEL = ('俯视', 'top', 'top view', '仰视', 'bottom')
RIGHT_LABEL = ('右视', 'right', 'right view')
LEFT_LABEL = ('左视', 'left', 'left view')
BACK_LABEL = ('后视', 'back', 'rear')
SECTION_LABEL = ('剖视', '剖面', 'section', 'section view', '局部放大', 'detail', 'detail view')
ISO_LABEL = ('轴测', '等轴测', 'iso', 'isometric', '轴测图')
TITLE_LABEL = ('标题栏', 'title', '明细表', 'bom', '技术要求', '注：', 'notes')

ROLE_ORDER = ['front', 'top', 'right', 'left', 'back', 'bottom', 'section', 'iso', 'detail', 'table', 'title-block', 'unknown']


def texts_of(view):
    return [str(item.get('text') or '') for item in (view.get('texts') or [])]


def label_hits(view):
    hits = {}
    joined = ' '.join(texts_of(view)).lower()
    for role, keys in (
        ('front', FRONT_LABEL), ('top', TOP_LABEL), ('right', RIGHT_LABEL),
        ('left', LEFT_LABEL), ('back', BACK_LABEL), ('section', SECTION_LABEL),
        ('iso', ISO_LABEL),
    ):
        for key in keys:
            if key.lower() in joined:
                hits.setdefault(role, key)
    return hits


def view_size(view):
    bbox = view.get('bboxMm') or [0, 0, 0, 0]
    return abs(float(bbox[2]) - float(bbox[0])), abs(float(bbox[3]) - float(bbox[1]))


def view_center(view):
    bbox = view.get('bboxMm') or [0, 0, 0, 0]
    return (float(bbox[0]) + float(bbox[2])) / 2.0, (float(bbox[1]) + float(bbox[3])) / 2.0


def page_center(view):
    """
    页面绝对坐标（用于布局判断）；优先 pageBoxMm，否则用 view-local + 页面坐标
    """
    page = view.get('pageBoxMm')
    if isinstance(page, (list, tuple)) and len(page) == 4:
        return ((float(page[0]) + float(page[2])) / 2.0, (float(page[1]) + float(page[3])) / 2.0)
    return view_center(view)


def dims(view):
    return view.get('dimensions') or []


def circlesValue(view):
    return [c for c in (view.get('circles') or []) if float(c.get('r') or c.get('radius') or 0) > 0]


def segmentsValue(view):
    return view.get('segments') or []


def diagonal_fractionValue(view):
    """
    斜线占比（按长度加权，只统计长线段，避免圆弧离散产生的短斜线误判轴测图）
    """
    segments = segmentsValue(view)
    if not segments:
        return 0.0, 0
    bbox = view.get('bboxMm') or [0, 0, 1, 1]
    diagonal_length = math.hypot(float(bbox[2]) - float(bbox[0]), float(bbox[3]) - float(bbox[1]))
    min_length = max(1.5, diagonal_length * 0.01)
    diagonal = 0.0
    total = 0.0
    count = 0
    for segment in segments:
        dx = float(segment[2]) - float(segment[0])
        dy = float(segment[3]) - float(segment[1])
        length = math.hypot(dx, dy)
        if length < min_length:
            continue
        total += length
        count += 1
        angle = math.degrees(math.atan2(dy, dx)) % 180.0
        if 12.0 <= angle <= 78.0 or 102.0 <= angle <= 168.0:
            diagonal += length
    return (diagonal / total if total else 0.0), count


def hatch_score(view):
    hatch = view.get('hatch') or {}
    try:
        score = float(hatch.get('score') or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    if score > 0:
        return score
    try:
        return float(view.get('hatchScore') or 0.0)
    except (TypeError, ValueError):
        return 0.0


def closed_loop_count(view):
    count = 0
    for loop in view.get('loops') or []:
        if isinstance(loop, dict) and loop.get('closed') is not False:
            count += 1
    return count


def base_scores(views):
    """
    每个视图的候选角色得分表
    """
    scores = {}
    for view in views:
        view_id = view.get('id')
        width, height = view_size(view)
        area = width * height
        scores[view_id] = {'sizes': (width, height), 'area': area, 'roles': {}, 'reasons': []}
        table = scores[view_id]['roles']
        for role, key in label_hits(view).items():
            table[role] = max(table.get(role, 0.0), 0.95)
            scores[view_id]['reasons'].append('文字标签「%s」→ %s' % (key, role))
        hatch = hatch_score(view)
        diagonal_fraction, seg_total = diagonal_fractionValue(view)
        if hatch >= 0.10:
            table['section'] = max(table.get('section', 0.0), 0.8)
            scores[view_id]['reasons'].append('剖面线占比 %.2f → section' % hatch)
        if seg_total >= 8 and diagonal_fraction >= 0.35:
            table['iso'] = max(table.get('iso', 0.0), 0.7)
            scores[view_id]['reasons'].append('斜线占比 %.2f → iso' % diagonal_fraction)
        circles = circlesValue(view)
        if circles:
            table['front'] = max(table.get('front', 0.0), 0.25 + min(len(circles), 20) * 0.01)
        if closed_loop_count(view) == 0:
            table['table'] = max(table.get('table', 0.0), 0.5)
    return scores


def layout_vote(views, scores, front_id):
    """
    按「长对正/高平齐/宽相等」布局投票
    """
    if front_id is None:
        return
    front = next((item for item in views if item.get('id') == front_id), None)
    if front is None:
        return
    fw, fh = scores[front_id]['sizes']
    fx, fy = page_center(front)
    for view in views:
        view_id = view.get('id')
        if view_id == front_id:
            continue
        width, height = scores[view_id]['sizes']
        vx, vy = page_center(view)
        table = scores[view_id]['roles']
        reason = []
        # 长对正：宽度近似相等，且在正视图上方/下方
        if abs(width - fw) <= max(1.0, fw * 0.03):
            if vy > fy:
                table['top'] = max(table.get('top', 0.0), 0.62)
                reason.append('宽度 %.1f≈正视图宽 %.1f 且位于上方 → top' % (width, fw))
            elif vy < fy:
                table['bottom'] = max(table.get('bottom', 0.0), 0.55)
                reason.append('宽度 %.1f≈正视图宽 %.1f 且位于下方 → bottom' % (width, fw))
        # 高平齐：高度近似相等，且在正视图右侧/左侧
        if abs(height - fh) <= max(1.0, fh * 0.03):
            if vx > fx:
                table['right'] = max(table.get('right', 0.0), 0.62)
                reason.append('高度 %.1f≈正视图高 %.1f 且位于右侧 → right' % (height, fh))
            elif vx < fx:
                table['left'] = max(table.get('left', 0.0), 0.62)
                reason.append('高度 %.1f≈正视图高 %.1f 且位于左侧 → left' % (height, fh))
        if reason:
            scores[view_id]['reasons'].extend(reason)


def extended_rows(views, scores):
    """
    派生（非第一角/第三角）布局：俯视图可能在下方（第一角），侧视在左
    """
    # 已由 _layout_vote 覆盖上下左右；这里补充「共享尺寸但不严格共线」的配对候选。
    pass


def pair_views(views, scores):
    """
    输出配对表：{front, top, right, ...} 及共享尺寸检查
    """
    valid = {view.get('id'): view for view in views}
    best = {}
    for view in views:
        view_id = view.get('id')
        table = scores[view_id]['roles']
        if not table:
            best[view_id] = ('unknown', 0.0, [])
            continue
        role, score = max(table.items(), key=lambda item: (item[1], -role_penalty(item[0])))
        best[view_id] = (role, score, scores[view_id]['reasons'])

    # 保证同一角色最多一个（冲突时保留得分高者，另一者降级）
    role_owner = {}
    for view_id, (role, score, reasons) in sorted(best.items(), key=lambda item: -item[1][1]):
        if role in ('front', 'top', 'right', 'left', 'back', 'bottom', 'section'):
            if role in role_owner:
                best[view_id] = ('unknown', score * 0.5, reasons + ['角色 %s 已被 %s 占用' % (role, role_owner[role])])
            else:
                role_owner[role] = view_id

    # 若仍无 front：取面积最大且非 iso/section/table 的视图
    if 'front' not in role_owner:
        candidates = [
            view for view in views
            if best[view.get('id')][0] not in ('iso', 'section', 'table', 'title-block', 'detail')
        ]
        if candidates:
            front = max(candidates, key=lambda item: scores[item.get('id')]['area'])
            view_id = front.get('id')
            best[view_id] = ('front', 0.45, scores[view_id]['reasons'] + ['无标签/布局证据，取面积最大视图 → front'])
            role_owner['front'] = view_id

    # 用 front 再补一轮布局投票后重算（只补空角色）
    front_id = role_owner.get('front')
    if front_id:
        layout_vote(views, scores, front_id)
        for view in views:
            view_id = view.get('id')
            role, score, reasons = best[view_id]
            if role == 'unknown':
                table = scores[view_id]['roles']
                table.pop('front', None)
                if table:
                    new_role, new_score = max(table.items(), key=lambda item: (item[1], -role_penalty(item[0])))
                    if new_role not in role_owner:
                        best[view_id] = (new_role, new_score, scores[view_id]['reasons'])
                        role_owner[new_role] = view_id

    # 无 top/right 时，按尺寸匹配补角色（仅形状证据）
    fw = fh = None
    if front_id:
        fw, fh = scores[front_id]['sizes']
    for view in views:
        view_id = view.get('id')
        role, score, reasons = best[view_id]
        if role != 'unknown':
            continue
        width, height = scores[view_id]['sizes']
        table = scores[view_id]['roles']
        if fw is not None and abs(width - fw) <= max(1.0, fw * 0.03) and 'top' not in role_owner:
            best[view_id] = ('top', 0.5, reasons + ['宽度 %.1f≈正视图宽 %.1f → top' % (width, fw)])
            role_owner['top'] = view_id
        elif fh is not None and abs(height - fh) <= max(1.0, fh * 0.03) and 'right' not in role_owner:
            best[view_id] = ('right', 0.5, reasons + ['高度 %.1f≈正视图高 %.1f → right' % (height, fh)])
            role_owner['right'] = view_id

    pairing = {
        'front': role_owner.get('front'),
        'top': role_owner.get('top'),
        'right': role_owner.get('right'),
        'left': role_owner.get('left'),
        'section': role_owner.get('section'),
        'iso': role_owner.get('iso'),
    }
    checks = []
    front_view = valid.get(front_id) if front_id else None
    top_view = valid.get(role_owner.get('top')) if role_owner.get('top') else None
    side_view = valid.get(role_owner.get('right') or role_owner.get('left')) if (role_owner.get('right') or role_owner.get('left')) else None
    if front_view and top_view:
        fw, fh = view_size(front_view)
        tw, th = view_size(top_view)
        checks.append({
            'name': 'front_top_长对正',
            'shared': 'width',
            'frontMm': round(fw, 3), 'topMm': round(tw, 3),
            'ok': abs(fw - tw) <= max(1.0, fw * 0.03),
        })
    if front_view and side_view:
        fw, fh = view_size(front_view)
        sw, sh = view_size(side_view)
        checks.append({
            'name': 'front_side_高平齐',
            'shared': 'height',
            'frontMm': round(fh, 3), 'sideMm': round(sh, 3),
            'ok': abs(fh - sh) <= max(1.0, fh * 0.03),
        })
    if top_view and side_view:
        tw, th = view_size(top_view)
        sw, sh = view_size(side_view)
        checks.append({
            'name': 'top_side_宽相等',
            'shared': 'depth',
            'topMm': round(th, 3), 'sideMm': round(sw, 3),
            'ok': abs(th - sw) <= max(1.0, max(th, sw) * 0.03),
        })
    return best, pairing, checks


def role_penalty(role):
    return ROLE_ORDER.index(role) if role in ROLE_ORDER else 99


def assign_roles(ir, overwrite=False):
    """
    原地更新 ir['views'] 的 role/roleConfidence/pairing/roleReasons；返回汇总 dict
    """
    views = [view for view in (ir.get('views') or []) if isinstance(view, dict)]
    if not views:
        return {'pairing': {}, 'checks': [], 'warnings': ['没有任何视图']}
    scores = base_scores(views)
    best, pairing, checks = pair_views(views, scores)
    warnings = []
    for view in views:
        view_id = view.get('id')
        role, score, reasons = best.get(view_id, ('unknown', 0.0, []))
        if overwrite or view.get('role') in (None, '', 'unknown'):
            view['role'] = role
        view['roleConfidence'] = round(float(score), 3)
        view['roleReasons'] = list(reasons)[:6]
    for check in checks:
        if not check.get('ok'):
            warnings.append('视图配对不一致：%s（%s %s vs %s %s）' % (
                check['name'], check.get('frontMm', check.get('topMm', '')),
                check.get('shared', ''), check.get('sideMm', check.get('topMm', '')), ''))
    # 把 pairing 里的视图 id 写进顶层
    ir['viewPairing'] = {
        key: (value if value else None) for key, value in pairing.items()
    }
    ir['pairingChecks'] = checks
    for warning in warnings:
        ir.setdefault('warnings', []).append(warning)
    return {
        'pairing': pairing,
        'checks': checks,
        'roles': {view.get('id'): view.get('role') for view in views},
        'confidences': {view.get('id'): view.get('roleConfidence') for view in views},
        'warnings': warnings,
    }


def paired_view(ir, role):
    pairing = ir.get('viewPairing') or {}
    view_id = pairing.get(role)
    if not view_id:
        return None
    for view in ir.get('views') or []:
        if view.get('id') == view_id:
            return view
    return None


def views_by_role(ir, role):
    return [view for view in (ir.get('views') or []) if view.get('role') == role]


def role_summary(ir):
    pairing = ir.get('viewPairing') or {}
    return {
        'roles': {view.get('id'): {'role': view.get('role'), 'confidence': view.get('roleConfidence')}
                  for view in (ir.get('views') or [])},
        'pairing': pairing,
        'checks': ir.get('pairingChecks') or [],
    }
