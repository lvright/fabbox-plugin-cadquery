"""
视图角色推断：front/top/right/left/section/detail/table/unknown。

优先使用：
1. 剖视/详图标签（A-A、局部放大、2:1 局部比例）；
2. 「长对正、高平齐」对齐关系 + 第一角投影布局（俯视图在下、左视图在右）
"""
import math

from pdfgeom import rect_area, rect_center


def overlap_ratio(a0, a1, b0, b1):
    inter = min(a1, b1) - max(a0, b0)
    span = min(a1 - a0, b1 - b0)
    if span <= 0:
        return 0.0
    return max(0.0, inter) / span


def labels_near(item, bbox, margin):
    cx, cy = item["center"]
    return (bbox[0] - margin <= cx <= bbox[2] + margin and
            bbox[1] - margin <= cy <= bbox[3] + margin)


def infer_roles(views, text_items, sheet, warnings):
    """
    就地写入 view['role'] / ['roleConfidence'] / ['viewKind']，返回 pageType
    """
    if not views:
        return "unknown"
    for view in views:
        view.setdefault("role", "unknown")
        view.setdefault("roleConfidence", 0.2)
        view.setdefault("viewKind", "outline")
        view.setdefault("warnings", [])
        view.setdefault("labels", [])
    if sheet.get("isTablePage"):
        views[0]["role"] = "table"
        views[0]["roleConfidence"] = 0.95
        views[0]["viewKind"] = "table"
        for other in views[1:]:
            other["role"] = "unknown"
        return "table"
    bbox_of = lambda view: view["bboxPt"]
    # 1) 剖视/详图标签与局部比例
    for view in views:
        bbox = bbox_of(view)
        height = max(1.0, bbox[3] - bbox[1])
        margin = max(18.0, height * 0.12)
        for item in text_items:
            token = item.get("token")
            if token in ("section_label", "view_word", "detail_scale") and labels_near(item, bbox, margin):
                view["labels"].append({"text": item.get("text"), "token": token,
                                       "letter": item.get("letter"), "word": item.get("word")})
        section_labels = [label for label in view["labels"] if label["token"] == "section_label"]
        detail_labels = [label for label in view["labels"] if label["token"] == "detail_scale"]
        words = [label for label in view["labels"] if label["token"] == "view_word"]
        hatch_score = (view.get("hatch") or {}).get("score", 0.0)
        if section_labels or any(word.get("word") in ("剖视", "剖面") for word in words) or hatch_score >= 0.6:
            view["role"] = "section"
            view["roleConfidence"] = 0.9 if section_labels else 0.7
            view["viewKind"] = "section"
        elif detail_labels or any(word.get("word") in ("局部放大", "放大图", "详图") for word in words):
            view["role"] = "detail"
            view["roleConfidence"] = 0.85 if detail_labels else 0.7
            view["viewKind"] = "detail"
    remaining = [view for view in views if view["role"] not in ("section", "detail", "table")]
    if not remaining:
        return "assembly" if sheet.get("bom") else "part"
    # 2) 主视图：面积最大、位置偏左上
    def front_score(view):
        bbox = bbox_of(view)
        area = rect_area(bbox)
        return area
    remaining.sort(key=front_score, reverse=True)
    front = remaining[0]
    # 多视图时优先选「左上」的大视图（第一个）
    if len(remaining) > 2:
        candidates = remaining[:3]
        candidates.sort(key=lambda view: (round(bbox_of(view)[1] / 30.0), bbox_of(view)[0]))
        # 只有位置明显偏左上且面积不太小才替换
        if rect_area(bbox_of(candidates[0])) >= rect_area(bbox_of(front)) * 0.35:
            front = candidates[0]
    front["role"] = "front"
    front["roleConfidence"] = 0.75 if len(remaining) > 1 else 0.55
    fbbox = bbox_of(front)
    fcx, fcy = rect_center(fbbox)
    for view in remaining[1:]:
        bbox = bbox_of(view)
        cx, cy = rect_center(bbox)
        overlap_x = overlap_ratio(bbox[0], bbox[2], fbbox[0], fbbox[2])
        overlap_y = overlap_ratio(bbox[1], bbox[3], fbbox[1], fbbox[3])
        if overlap_x >= 0.55 and cy > fcy:
            view["role"] = "top"
            view["roleConfidence"] = 0.55 + 0.35 * overlap_x
        elif overlap_x >= 0.55 and cy < fcy:
            view["role"] = "bottom"
            view["roleConfidence"] = 0.5 + 0.3 * overlap_x
        elif overlap_y >= 0.55 and cx > fcx:
            view["role"] = "left"   # 第一角投影：右置为左视图
            view["roleConfidence"] = 0.5 + 0.35 * overlap_y
        elif overlap_y >= 0.55 and cx < fcx:
            view["role"] = "right"
            view["roleConfidence"] = 0.5 + 0.3 * overlap_y
        else:
            # 无法对齐：按相对位置给弱角色
            if cy > fcy and overlap_x >= 0.3:
                view["role"] = "top"
                view["roleConfidence"] = 0.35
            elif cx > fcx and overlap_y >= 0.3:
                view["role"] = "left"
                view["roleConfidence"] = 0.32
            else:
                view["role"] = "unknown"
                view["roleConfidence"] = 0.2
        view["viewKind"] = view.get("viewKind") or "outline"
        view["alignment"] = {"overlapX": round(overlap_x, 3), "overlapY": round(overlap_y, 3)}
    # 无明确对齐的多视图：提示
    unknown = [view for view in views if view.get("role") == "unknown"]
    if unknown:
        warnings.append("有 %d 个视图角色无法推断（缺少对齐关系/标签）" % len(unknown))
    page_type = "assembly" if sheet.get("bom") else "part"
    if len(views) == 1:
        page_type = "part"
    return page_type
