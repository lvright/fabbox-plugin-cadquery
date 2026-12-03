"""
视图切分：按轮廓线宽的连通域 + 间距聚类。

思路：只把「轮廓宽度」的线段栅格化 → 形态学膨胀（桥梁接小缺口）→ 连通域；
大轮廓（外轮廓）与小轮廓（孔/圆弧）按 bbox 邻接合并成视图；尺寸线/文字/图框/标题栏/表格
在栅格化前剔除
"""
import math

import numpy as np

from pdfgeom import (MM_PER_PT, rect_area, rect_center, rect_contains_point,
                     rect_intersect, rect_size)

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None

PX_PER_PT = 3.0
GAP_PAPER_MM = 0.45
MIN_SIDE_PAPER_MM = 0.9
MIN_AREA_PAPER_MM2 = 0.8


def paper_px(mm):
    return mm * (1.0 / MM_PER_PT) * PX_PER_PT


def width_classes(prims):
    """
    按线段宽度聚类：返回 [{width, count, thickness}]（粗→细）
    """
    counts = {}
    for segment in prims["segments"]:
        width = round(segment["w"], 3)
        counts[width] = counts.get(width, 0) + 1
    classes = [{"width": width, "count": count} for width, count in counts.items() if count >= 3]
    classes.sort(key=lambda item: item["width"], reverse=True)
    return classes


def segment_in_rect(segment, rect, pad=0.0):
    for x, y in ((segment["x1"], segment["y1"]), (segment["x2"], segment["y2"]),
                 ((segment["x1"] + segment["x2"]) / 2.0, (segment["y1"] + segment["y2"]) / 2.0)):
        if rect_contains_point(rect, (x, y), pad=pad):
            return True
    return False


def build_mask(prims, width, tolerance, frame_excluded, exclude_rects):
    height_px = int(math.ceil(prims["heightPt"] * PX_PER_PT)) + 2
    width_px = int(math.ceil(prims["widthPt"] * PX_PER_PT)) + 2
    mask = np.zeros((height_px, width_px), dtype=np.uint8)
    used = 0
    for index, segment in enumerate(prims["segments"]):
        if index in frame_excluded:
            continue
        if abs(segment["w"] - width) > tolerance:
            continue
        if any(segment_in_rect(segment, rect) for rect in exclude_rects):
            continue
        p1 = (int(round(segment["x1"] * PX_PER_PT)), int(round(segment["y1"] * PX_PER_PT)))
        p2 = (int(round(segment["x2"] * PX_PER_PT)), int(round(segment["y2"] * PX_PER_PT)))
        thickness = max(1, int(round(segment["w"] * PX_PER_PT)))
        cv2.line(mask, p1, p2, 255, thickness, lineType=cv2.LINE_8)
        used += 1
    return mask, used


def component_boxes(mask, min_side_px, min_area_px):
    if cv2 is None:
        return []
    gap_px = int(round(paper_px(GAP_PAPER_MM)))
    kernel = np.ones((gap_px, gap_px), dtype=np.uint8)
    dilated = cv2.dilate(mask, kernel, iterations=1)
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(dilated, connectivity=8)
    boxes = []
    for label in range(1, count):
        x, y, w, h, area = stats[label]
        if w < min_side_px or h < min_side_px or area < min_area_px:
            continue
        # 还原到原始（未膨胀）bbox
        sub = mask[y:y + h, x:x + w]
        ys, xs = np.nonzero(sub)
        if len(xs) == 0:
            continue
        x0 = x + int(xs.min())
        x1 = x + int(xs.max()) + 1
        y0 = y + int(ys.min())
        y1 = y + int(ys.max()) + 1
        boxes.append({"bboxPx": [x0, y0, x1, y1], "areaPx": int(area)})
    return boxes


def merge_components(boxes, merge_pad_px):
    """
    把孔/小圆弧等独立连通域并入邻近大轮廓（bbox 扩张后相交即合并）
    """
    boxes = sorted(boxes, key=lambda item: item["areaPx"], reverse=True)
    clusters = []
    for box in boxes:
        placed = False
        for cluster in clusters:
            x0, y0, x1, y1 = cluster["bboxPx"]
            bx0, by0, bx1, by1 = box["bboxPx"]
            if (bx0 <= x1 + merge_pad_px and bx1 >= x0 - merge_pad_px and
                    by0 <= y1 + merge_pad_px and by1 >= y0 - merge_pad_px):
                cluster["members"].append(box)
                cluster["bboxPx"] = [min(x0, bx0), min(y0, by0), max(x1, bx1), max(y1, by1)]
                placed = True
                break
        if not placed:
            clusters.append({"bboxPx": list(box["bboxPx"]), "members": [box],
                             "areaPx": box["areaPx"]})
    for cluster in clusters:
        cluster["areaPx"] = sum(member["areaPx"] for member in cluster["members"])
        cluster["count"] = len(cluster["members"])
    clusters.sort(key=lambda item: rect_area_px(item["bboxPx"]), reverse=True)
    return clusters


def rect_area_px(bbox):
    return max(0, bbox[2] - bbox[0]) * max(0, bbox[3] - bbox[1])


def score_candidate(clusters, frame_area_pt2, page_area_pt2):
    count = len(clusters)
    if count == 0 or count > 40:
        return -1.0
    areas = [rect_area_px(cluster["bboxPx"]) / (PX_PER_PT ** 2) for cluster in clusters]
    total_area = sum(areas)
    coverage = total_area / max(1.0, frame_area_pt2)
    if coverage < 0.0025:
        return -1.0
    if areas and max(areas) / max(1.0, page_area_pt2) > 0.75:
        return -1.0
    score = min(coverage, 0.5) * 3.0
    if count <= 10:
        score += 1.5
    elif count <= 16:
        score += 0.3
    else:
        score -= (count - 16) * 0.15
    if coverage > 0.85:
        score -= 1.0
    return score


def split_views(prims, sheet, frame_excluded, warnings=None):
    """
    返回 ([{bboxPt, ...}], info)。

    线宽语义：CAD 导出的 PDF 中「粗实线」是零件可见轮廓，细实线用于尺寸线/中心线/剖面线。
    因此按线宽从粗到细尝试，取第一个能形成合理视图集合的线宽（粗线优先）
    """
    warnings = warnings if warnings is not None else []
    classes = width_classes(prims)
    if not classes:
        warnings.append("页面没有可用矢量线段，无法切分视图")
        return [], {"width": None, "candidateWidths": []}
    exclude_rects = list(sheet.get("excludeRects") or [])
    frame = sheet.get("outerFrame") or [0, 0, prims["widthPt"], prims["heightPt"]]
    frame_area = max(1.0, rect_area(frame))
    page_area = prims["widthPt"] * prims["heightPt"]
    min_side_px = int(round(paper_px(MIN_SIDE_PAPER_MM)))
    min_area_px = int(round(paper_px(MIN_SIDE_PAPER_MM) * paper_px(MIN_SIDE_PAPER_MM) * 0.5))
    merge_pad_px = int(round(paper_px(1.2)))

    trials = []
    for index, item in enumerate(classes[:6]):
        width = item["width"]
        tolerance = max(0.03, width * 0.08)
        mask, used = build_mask(prims, width, tolerance, frame_excluded, exclude_rects)
        if used < 3:
            continue
        boxes = component_boxes(mask, min_side_px, min_area_px)
        clusters = merge_components(boxes, merge_pad_px)
        clusters = [cluster for cluster in clusters
                    if min(cluster["bboxPx"][2] - cluster["bboxPx"][0],
                           cluster["bboxPx"][3] - cluster["bboxPx"][1]) >= min_side_px]
        score = score_candidate(clusters, frame_area, page_area)
        trials.append({"width": width, "tolerance": tolerance, "score": score,
                       "clusters": clusters, "usedSegments": used, "index": index})
    chosen = None
    for trial in trials:  # 粗线优先
        if trial["score"] > 0 and len(trial["clusters"]) <= 16:
            chosen = trial
            break
    if chosen is None:
        valid = [trial for trial in trials if trial["score"] > 0]
        if not valid:
            warnings.append("轮廓线宽连通域切分失败，回退整页内容区当单视图")
            fallback = [{"bboxPt": [frame[0] + 6, frame[1] + 6, frame[2] - 6, frame[3] - 6],
                         "widthClassPt": classes[0]["width"], "componentCount": 1,
                         "coverage": 0.0, "fallback": True}]
            return fallback, {"width": classes[0]["width"],
                              "candidateWidths": [item["width"] for item in classes],
                              "score": 0.0}
        valid.sort(key=lambda trial: trial["score"], reverse=True)
        chosen = valid[0]
    if chosen["index"] > 0:
        warnings.append("比轮廓线更粗的线宽（%s）未形成合理视图，改用 %.2fpt 切分" %
                        (", ".join("%.2f" % item["width"] for item in classes[:chosen["index"]]), chosen["width"]))
    views = []
    for cluster in chosen["clusters"]:
        x0, y0, x1, y1 = [value / PX_PER_PT for value in cluster["bboxPx"]]
        views.append({
            "bboxPt": [x0 - 0.4, y0 - 0.4, x1 + 0.4, y1 + 0.4],
            "widthClassPt": chosen["width"],
            "componentCount": cluster["count"],
            "coverage": round(cluster["areaPx"] / (PX_PER_PT ** 2) / max(1.0, frame_area), 5),
        })
    views.sort(key=lambda view: (round(view["bboxPt"][1] / 40.0), view["bboxPt"][0]))
    if len(views) > 12:
        warnings.append("切分出 %d 个视图（>12），可能把尺寸/表格误判为视图" % len(views))
    classes_order = sorted({trial["width"] for trial in trials})
    return views, {"width": chosen["width"], "candidateWidths": classes_order,
                   "score": chosen["score"], "clusterCount": len(views)}


def refine_view_box(prims, view, exclude_rects, frame_excluded, margin_px_pt=2.0):
    """
    把视图 bbox 扩展到紧邻的轮廓线段（处理膨胀/过滤导致的 1-2pt 收缩）
    """
    x0, y0, x1, y1 = view["bboxPt"]
    width = view.get("widthClassPt")
    for index, segment in enumerate(prims["segments"]):
        if index in frame_excluded:
            continue
        if abs(segment["w"] - width) > max(0.03, width * 0.08):
            continue
        if any(segment_in_rect(segment, rect) for rect in exclude_rects):
            continue
        sx0 = min(segment["x1"], segment["x2"])
        sx1 = max(segment["x1"], segment["x2"])
        sy0 = min(segment["y1"], segment["y2"])
        sy1 = max(segment["y1"], segment["y2"])
        if sx0 >= x0 - margin_px_pt and sx1 <= x1 + margin_px_pt and sy0 >= y0 - margin_px_pt and sy1 <= y1 + margin_px_pt:
            continue
        # 紧贴 bbox 的线段纳入
        if (sx1 >= x0 - margin_px_pt and sx0 <= x1 + margin_px_pt and
                sy1 >= y0 - margin_px_pt and sy0 <= y1 + margin_px_pt):
            x0 = min(x0, sx0)
            x1 = max(x1, sx1)
            y0 = min(y0, sy0)
            y1 = max(y1, sy1)
    view["bboxPt"] = [x0, y0, x1, y1]
    return view


def assign_segments_to_views(prims, views, frame_excluded, exclude_rects):
    """
    把线段分配到视图（bbox 相交即归属最近的视图）
    """
    assignments = [[] for _ in views]
    for index, segment in enumerate(prims["segments"]):
        if index in frame_excluded:
            continue
        cx = (segment["x1"] + segment["x2"]) / 2.0
        cy = (segment["y1"] + segment["y2"]) / 2.0
        if any(rect_contains_point(rect, (cx, cy), pad=1.0) for rect in exclude_rects):
            continue
        best = None
        for view_index, view in enumerate(views):
            x0, y0, x1, y1 = view["bboxPt"]
            if x0 - 1.0 <= cx <= x1 + 1.0 and y0 - 1.0 <= cy <= y1 + 1.0:
                distance = 0.0
            else:
                dx = max(x0 - cx, 0.0, cx - x1)
                dy = max(y0 - cy, 0.0, cy - y1)
                distance = math.hypot(dx, dy)
            if best is None or distance < best[0]:
                best = (distance, view_index)
        if best is not None and best[0] <= 2.0:
            assignments[best[1]].append(index)
    return assignments


def tighten_view_box(prims, view, contour_width, exclude_rects, frame_excluded, tolerance=None):
    """
    用真正落在视图内的轮廓线段收紧 bbox（去掉形态学膨胀带来的 1-2pt 余量）
    """
    if contour_width is None or view.get("fallback"):
        return view
    if tolerance is None:
        tolerance = max(0.03, contour_width * 0.08)
    x0, y0, x1, y1 = view["bboxPt"]
    pad = 3.0
    points = []
    for index, segment in enumerate(prims["segments"]):
        if index in frame_excluded or abs(segment["w"] - contour_width) > tolerance:
            continue
        if any(segment_in_rect(segment, rect) for rect in exclude_rects):
            continue
        for x, y in ((segment["x1"], segment["y1"]), (segment["x2"], segment["y2"])):
            if x0 - pad <= x <= x1 + pad and y0 - pad <= y <= y1 + pad:
                points.append((x, y))
    if len(points) >= 2:
        nxs = [point[0] for point in points]
        nys = [point[1] for point in points]
        view["bboxPt"] = [min(nxs) - 0.15, min(nys) - 0.15, max(nxs) + 0.15, max(nys) + 0.15]
    return view
