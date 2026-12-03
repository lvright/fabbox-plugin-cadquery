"""
多源比例校准。

来源优先级：
1. `dimension`  —— 尺寸标注文字值与对应尺寸线几何长度的稳健回归（RANSAC/中位数）；
2. `title`      —— 标题栏比例文字 `1:x` / `x:1`（需要知道 PDF 纸张相对原图纸纸的打印比例）；
3. `page-label` —— 页面上的局部比例标注（放大图/剖视）；
4. `sheet`      —— 已知图幅反推（本实现只做诊断，不主动采用）；
5. `fallback`   —— 无尺寸时按「PDF 纸张=原图纸纸张」或 1:1 pt→mm 兜底，强制 low 置信。

核心量：
* `mmPerPt`：真实毫米 / PDF pt（real mm per PDF point）—— 校准最终产物；
* `realPerPaper`：真实毫米 / PDF 纸张毫米；
* 标题栏比例 T：真实毫米 / 原图纸纸张毫米；
* plotScale S：原图纸纸张毫米 / PDF 纸张毫米；三者的关系 `realPerPaper = T * S`
"""
import math
import re

from pdfgeom import MM_PER_PT, PT_PER_MM, rect_center, segment_length

NICE_PLOT_SCALES = (0.25, 1.0 / 2.8284271247461903, 0.5, 1.0 / 1.4142135623730951,
                    1.0, 1.4142135623730951, 2.0, 2.8284271247461903, 4.0)
DIMENSION_KINDS_FOR_CALIBRATION = ("linear", "diameter", "thread")


def unit(x, y):
    length = math.hypot(x, y)
    if length <= 1e-9:
        return 0.0, 0.0
    return x / length, y / length


def build_thin_segments(prims, frame_excluded, exclude_rects, contour_width, max_width=None):
    """
    尺寸线/引出线候选：比轮廓线更细的线段，排除图框与标题栏/表格区域
    """
    from pdfgeom import rect_contains_point

    if max_width is None:
        max_width = contour_width * 0.95 if contour_width else 1.0
    result = []
    for index, segment in enumerate(prims["segments"]):
        if index in frame_excluded:
            continue
        if segment["w"] > max_width + 1e-6:
            continue
        cx = (segment["x1"] + segment["x2"]) / 2.0
        cy = (segment["y1"] + segment["y2"]) / 2.0
        if any(rect_contains_point(rect, (cx, cy), pad=2.0) for rect in (exclude_rects or [])):
            continue
        result.append({"index": index, "seg": segment,
                       "length": segment_length(segment),
                       "unit": unit(segment["x2"] - segment["x1"], segment["y2"] - segment["y1"])})
    return result


def arrow_tips_near(arrows, x, y, tolerance):
    count = 0
    for arrow in arrows:
        tip = arrow["tip"]
        if math.hypot(tip[0] - x, tip[1] - y) <= tolerance:
            count += 1
    return count


def match_dimension_candidates(dimension_items, thin_segments, arrows, text_height):
    """
    给每个尺寸文字找候选尺寸线；返回 {item_index: [candidate...]}
    """
    matches = {}
    for item_index, item in enumerate(dimension_items):
        kind = item.get("kind")
        if kind not in DIMENSION_KINDS_FOR_CALIBRATION:
            continue
        value = item["value"]
        if value is None or value <= 0:
            continue
        direction = item.get("dir") or (1.0, 0.0)
        ux, uy = unit(direction[0], direction[1])
        if abs(ux) + abs(uy) < 0.5:
            ux, uy = 1.0, 0.0
        cx, cy = item["center"]
        height = max(1.0, item["heightPt"])
        # 文字 bbox 在方向轴上的半宽
        bbox = item["bbox"]
        corners = [(bbox[0], bbox[1]), (bbox[2], bbox[1]), (bbox[2], bbox[3]), (bbox[0], bbox[3])]
        projections = [(x - cx) * ux + (y - cy) * uy for x, y in corners]
        half_text = max(1.0, (max(projections) - min(projections)) / 2.0)
        candidates = []
        for entry in thin_segments:
            segment = entry["seg"]
            length = entry["length"]
            if length < 1.2:
                continue
            sx, sy = entry["unit"]
            parallel = abs(ux * sy - uy * sx)
            if parallel > 0.10:  # ~5.7°
                continue
            px, py = segment["x1"], segment["y1"]
            rx, ry = cx - px, cy - py
            cross = sx * ry - sy * rx
            distance = abs(cross)
            if distance > max(6.0 * height, 42.0):
                continue
            along = rx * sx + ry * sy
            t = along / length
            if t < -0.25 or t > 1.25:
                continue
            centre_offset = abs(t - 0.5)
            # 文字应大致落在尺寸线中段附近
            if centre_offset > 0.45 and abs(along) > length * 0.5 + half_text + 2.0 * height:
                continue
            tips = (arrow_tips_near(arrows, segment["x1"], segment["y1"], max(1.5, 0.03 * length)) +
                    arrow_tips_near(arrows, segment["x2"], segment["y2"], max(1.5, 0.03 * length)))
            score = distance / height + 2.4 * centre_offset + parallel * 6.0
            score -= {0: 0.0, 1: 1.2, 2: 3.0}.get(min(tips, 2), 3.0)
            factor = value / (length * MM_PER_PT)
            candidates.append({
                "itemIndex": item_index,
                "segIndex": entry["index"],
                "lengthPt": round(length, 4),
                "factor": factor,
                "score": round(score, 4),
                "tips": tips,
                "bbox": [min(segment["x1"], segment["x2"]), min(segment["y1"], segment["y2"]),
                         max(segment["x1"], segment["x2"]), max(segment["y1"], segment["y2"])],
            })
        if candidates:
            candidates.sort(key=lambda candidate: candidate["score"])
            matches[item_index] = candidates[:6]
    return matches


def robust_cluster(values, rel_tolerance=0.03, length_weights=None):
    """
    一维稳健聚类：返回最大簇的值列表（按中位数相对容差）
    """
    if not values:
        return []
    ordered = sorted(range(len(values)), key=lambda index: values[index])
    groups = []
    current = [ordered[0]]
    for position in range(1, len(ordered)):
        index = ordered[position]
        previous = current[-1]
        reference = max(1e-9, (values[index] + values[previous]) / 2.0)
        if abs(values[index] - values[previous]) <= reference * rel_tolerance:
            current.append(index)
        else:
            groups.append(current)
            current = [index]
    groups.append(current)

    def group_weight(group):
        weight = sum(length_weights[index] if length_weights else 1.0 for index in group)
        return (len(group), weight)

    groups.sort(key=group_weight, reverse=True)
    return groups[0]


def median(values):
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[len(ordered) // 2]


def snap_plot_scale(ratio, tolerance=0.025):
    best = None
    for candidate in NICE_PLOT_SCALES:
        delta = abs(ratio / candidate - 1.0)
        if delta <= tolerance and (best is None or delta < best[0]):
            best = (delta, candidate)
    return best[1] if best else None


def label_near_view(item, view_bbox, margin):
    cx, cy = item["center"]
    x0, y0, x1, y1 = view_bbox
    return (x0 - margin <= cx <= x1 + margin) and (y0 - margin <= cy <= y1 + margin)


def line_near_view(candidate, view_bbox, margin):
    x0, y0, x1, y1 = view_bbox
    bx0, by0, bx1, by1 = candidate["bbox"]
    if bx1 < x0 - margin or bx0 > x1 + margin or by1 < y0 - margin or by0 > y1 + margin:
        return False
    return True


def associate_to_views(dimension_items, matches, view_boxes, text_height):
    """
    把尺寸关联到视图（按尺寸线/文字位置到视图框的距离）
    """
    assignment = {}
    margin = max(8.0, text_height * 5.0)
    for item_index, candidates in matches.items():
        item = dimension_items[item_index]
        for view_index, view in enumerate(view_boxes):
            bbox = view["bboxPt"]
            if label_near_view(item, bbox, margin) or line_near_view(candidates[0], bbox, margin * 0.6):
                assignment.setdefault(item_index, view_index)
                break
        else:
            # 取最近的视图
            best = None
            cx, cy = item["center"]
            for view_index, view in enumerate(view_boxes):
                x0, y0, x1, y1 = view["bboxPt"]
                dx = max(x0 - cx, 0.0, cx - x1)
                dy = max(y0 - cy, 0.0, cy - y1)
                distance = math.hypot(dx, dy)
                if best is None or distance < best[0]:
                    best = (distance, view_index)
            if best is not None and best[0] <= margin * 2.0:
                assignment[item_index] = best[1]
    return assignment


def cluster_samples(samples, rel_tolerance=0.03):
    if not samples:
        return None
    values = [sample["factor"] for sample in samples]
    weights = [math.log1p(sample["lengthPt"] / 5.0) for sample in samples]
    group = robust_cluster(values, rel_tolerance, weights)
    chosen = [samples[index] for index in group]
    factor = median([sample["factor"] for sample in chosen])
    spread = (max(sample["factor"] for sample in chosen) - min(sample["factor"] for sample in chosen)) / factor if factor else 0.0
    return {"factor": factor, "samples": chosen, "spread": spread}


def select_candidates(dimension_items, matches, target_factor, tolerance=0.06):
    """
    第二轮：为每个尺寸挑选与目标系数一致的候选（否则保留最高分候选）
    """
    selected = {}
    for item_index, candidates in matches.items():
        best = None
        for candidate in candidates:
            deviation = abs(candidate["factor"] / target_factor - 1.0) if target_factor else 0.0
            rank = (deviation > tolerance, deviation, candidate["score"])
            if best is None or rank < best[0]:
                best = (rank, candidate)
        selected[item_index] = best[1]
    return selected


def calibrate_page(prims, sheet, text_items, view_boxes, contour_width, frame_excluded,
                   warnings=None):
    """
    执行多源校准；返回 calibration dict（含 per-view 结果与已用线段索引）
    """
    warnings = warnings if warnings is not None else []
    dimension_items = []
    dimension_text_index = {}
    for text_index, item in enumerate(text_items):
        if item.get("token") == "dimension":
            dimension_text_index[id(item)] = text_index
            dimension_items.append(item)
    text_height = median([item["heightPt"] for item in dimension_items]) if dimension_items else 6.0
    text_height = text_height or 6.0
    exclude_rects = list(sheet.get("excludeRects") or [])
    thin_segments = build_thin_segments(prims, frame_excluded, exclude_rects, contour_width)
    arrows = [arrow for arrow in prims.get("arrows") or []
              if not any(point_in_rect(arrow["tip"], rect, 2.0) for rect in exclude_rects)]
    matches = match_dimension_candidates(dimension_items, thin_segments, arrows, text_height)
    association = associate_to_views(dimension_items, matches, view_boxes, text_height)
    # 统一映射到 text_items 的索引
    matches = {dimension_text_index[id(dimension_items[index])]: value for index, value in matches.items()}
    association = {dimension_text_index[id(dimension_items[index])]: value for index, value in association.items()}

    title = sheet.get("title") or {}
    title_factor = title.get("scaleRealPerPaper")
    title_text = title.get("scaleText") or ""

    used_segments = set()
    all_samples = []
    # 第一轮：每个尺寸取最高分候选
    best_candidates = {item_index: candidates[0] for item_index, candidates in matches.items()}
    all_samples = samples_from(best_candidates, text_items)
    cluster = cluster_samples(all_samples)
    if cluster is None or len(cluster["samples"]) < 2:
        # 假设搜索：所有候选里找最大一致簇
        pooled = []
        for item_index, candidates in matches.items():
            for candidate in candidates:
                pooled.append({"itemIndex": item_index, "segIndex": candidate["segIndex"],
                               "lengthPt": candidate["lengthPt"], "factor": candidate["factor"],
                               "value": text_items[item_index]["value"]})
        cluster = cluster_samples(pooled)
        if cluster is not None:
            best_candidates = {}
            for sample in cluster["samples"]:
                current = best_candidates.get(sample["itemIndex"])
                if current is None or sample["lengthPt"] > current["lengthPt"]:
                    best_candidates[sample["itemIndex"]] = sample
            all_samples = samples_from(best_candidates, text_items)
            cluster = cluster_samples(all_samples)
    # 第二轮/第三轮精化
    for _iteration in range(2):
        if cluster is None or cluster["factor"] <= 0:
            break
        selected = select_candidates(text_items, matches, cluster["factor"])
        all_samples = samples_from(selected, text_items)
        refined = cluster_samples(all_samples)
        if refined is None or len(refined["samples"]) < 2:
            break
        if abs(refined["factor"] - cluster["factor"]) / cluster["factor"] < 0.002:
            cluster = refined
            break
        cluster = refined
    selected_candidates = {}
    if cluster is not None:
        used_segments = {sample["segIndex"] for sample in cluster["samples"]}
        selected_candidates = select_candidates(dimension_items, matches, cluster["factor"])

    # 页面级系数 ----
    calibration = {
        "mmPerPt": None,
        "realPerPaper": None,
        "source": "none",
        "samples": 0,
        "confidence": "low",
        "titleScaleText": title_text,
        "titleRealPerPaper": title_factor,
        "plotScale": None,
        "titleConsistent": None,
        "spread": None,
        "trustworthy": False,
        "textHeightPt": round(text_height, 3),
        "samplesDetail": [],
        "warnings": [],
    }
    view_contexts = [{"viewIndex": index, "bboxPt": view.get("bboxPt"),
                      "localScale": None, "factor": None, "source": None,
                      "samples": [], "confidence": "low"}
                     for index, view in enumerate(view_boxes)]

    # 局部比例标注 → 关联到视图
    for item in text_items:
        if item.get("token") in ("scale", "detail_scale"):
            for context in view_contexts:
                bbox = context["bboxPt"]
                margin = 30.0
                if label_near_view(item, bbox, margin):
                    real_per_paper = item.get("realPerPaper")
                    if real_per_paper:
                        context["localScale"] = {
                            "text": item.get("text") or item.get("scaleText"),
                            "realPerPaper": real_per_paper,
                            "bbox": item["bbox"],
                        }
                    break

    # 视图级尺寸样本
    samples_by_view = {context["viewIndex"]: [] for context in view_contexts}
    if cluster is not None:
        for sample in cluster["samples"]:
            view_index = association.get(sample["itemIndex"])
            if view_index is not None and view_index in samples_by_view:
                samples_by_view[view_index].append(sample)
    page_samples = []
    for context in view_contexts:
        context["samples"] = samples_by_view[context["viewIndex"]]
        if context["localScale"] is None:
            page_samples.extend(context["samples"])
    page_cluster = cluster_samples(page_samples) if page_samples else None

    if page_cluster is not None and len(page_cluster["samples"]) >= 2:
        factor = page_cluster["factor"]
        spread = page_cluster["spread"]
        count = len(page_cluster["samples"])
        confidence = "high" if (count >= 3 and spread <= 0.012) else ("medium" if spread <= 0.035 else "low")
        source = "dimensions"
    else:
        # 降级：标题栏比例 / 文本高度 / 1:1
        factor = None
        confidence = "low"
        spread = None
        source = "title" if title_factor else "none"
        estimate = None
        if title_factor:
            # 假设 PDF 纸张 == 原图纸纸张（plotScale=1）
            estimate = title_factor
            if dimension_items:
                heights = sorted(item["heightPt"] * MM_PER_PT for item in dimension_items)
                observed_mm = heights[len(heights) // 2]
                for standard_mm in (2.5, 3.5, 5.0, 7.0):
                    plot_scale = standard_mm / observed_mm if observed_mm > 0 else 1.0
                    snapped = snap_plot_scale(plot_scale, tolerance=0.10)
                    if snapped:
                        alt = title_factor * snapped
                        if abs(alt - estimate) / estimate > 0.02:
                            calibration["textHeightEstimate"] = {
                                "standardTextMm": standard_mm,
                                "observedTextMm": round(observed_mm, 3),
                                "plotScale": snapped,
                                "realPerPaper": round(alt, 4),
                            }
                        break
            warnings.append("尺寸线校准样本不足（%d 条），比例来源降级为标题栏 %r；"
                            "该系数默认 PDF 纸张=原图纸纸张，精度不可信" % (len(page_samples), title_text))
        else:
            factor = MM_PER_PT
            warnings.append("未找到任何尺寸/比例来源，按 PDF 1pt=0.3528mm 兜底；视图尺寸不可信（confidence=low）")
            source = "none"
        if estimate is not None:
            factor = estimate
            # 文本高度交叉检查（同标题栏假设）就绪后仅作诊断
            calibration["warnings"].append("比例降级：仅标题栏 %s（plotScale 假设 1）" % title_text)

    # 防护：与标题栏比例不相容且样本很少时，判为关联错误并降级到标题栏
    if factor is not None and title_factor and title_factor > 0 and confidence != "low":
        ratio = factor / title_factor
        if snap_plot_scale(ratio) is None and not (0.05 <= ratio <= 20.0):
            if calibration["samples"] <= 4:
                warnings.append("尺寸线标定系数 %.3f 与标题栏 %r 推导的打印比例 %.3f 不相容（样本仅 %d 条），"
                                "判为尺寸关联错误，降级为标题栏比例（low 置信）" %
                                (factor, title_text, ratio, calibration["samples"]))
                factor = title_factor
                source = "title"
                confidence = "low"
                spread = None
                page_cluster = None
    if factor is not None:
        calibration["realPerPaper"] = factor
        calibration["mmPerPt"] = factor * MM_PER_PT
        calibration["source"] = source
        calibration["samples"] = len(page_cluster["samples"]) if page_cluster else 0
        calibration["spread"] = round(spread, 5) if spread is not None else None
        calibration["confidence"] = confidence
        calibration["trustworthy"] = bool(page_cluster is not None and len(page_cluster["samples"]) >= 2 and confidence != "low")
        calibration["samplesDetail"] = [{
            "itemIndex": sample["itemIndex"],
            "value": sample["value"],
            "lengthPt": sample["lengthPt"],
            "factor": round(sample["factor"], 5),
            "text": text_items[sample["itemIndex"]]["text"],
        } for sample in (page_cluster["samples"] if page_cluster else [])]
        if title_factor:
            plot_scale = factor / title_factor
            snapped = snap_plot_scale(plot_scale)
            calibration["plotScale"] = round(snapped if snapped else plot_scale, 4)
            calibration["titleConsistent"] = bool(snapped is not None)
            if snapped is None:
                warnings.append("标题栏比例 %r 与尺寸标定不一致（推导打印比例 %.3f 非标准）" % (title_text, plot_scale))
            elif abs(snapped - plot_scale) / plot_scale > 0.02:
                warnings.append("标题栏比例 %r 与尺寸标定存在 %.1f%% 偏差（打印比例 %.3f 近似 %.3f）" %
                                (title_text, abs(snapped / plot_scale - 1.0) * 100.0, plot_scale, snapped))
        else:
            calibration["plotScale"] = None
            calibration["titleConsistent"] = None

    # 视图级系数 ----
    base_factor = calibration["realPerPaper"]
    plot_scale = calibration.get("plotScale") if calibration.get("titleConsistent") else None
    for context in view_contexts:
        own = cluster_samples(context["samples"]) if context["samples"] else None
        if context["localScale"] is not None:
            local = context["localScale"]
            if plot_scale is not None:
                factor = local["realPerPaper"] * plot_scale
                source = "page-label"
                confidence = "medium" if (calibration["confidence"] in ("high", "medium")) else "low"
            elif own is not None and len(own["samples"]) >= 2:
                factor = own["factor"]
                source = "dimensions"
                confidence = "high" if len(own["samples"]) >= 3 and own["spread"] <= 0.012 else "medium"
            else:
                factor = base_factor
                source = "page-label"
                confidence = "low"
                if base_factor:
                    warnings.append("视图局部比例 %r 无法与页面打印比例对照，暂用页面系数（低置信）" % local.get("text"))
            context.update({"factor": factor, "source": source, "confidence": confidence,
                            "localScale": local})
        elif own is not None and len(own["samples"]) >= 1:
            consistent = base_factor and abs(own["factor"] / base_factor - 1.0) <= 0.03
            if len(own["samples"]) >= 2 and (base_factor is None or consistent):
                context.update({"factor": own["factor"], "source": "dimensions",
                                "confidence": "high" if len(own["samples"]) >= 3 and own["spread"] <= 0.012 else "medium"})
            elif consistent:
                context["factor"] = base_factor
                context["source"] = "dimensions"
                context["confidence"] = "medium" if calibration["confidence"] == "high" else "low"
            else:
                context["factor"] = own["factor"]
                context["source"] = "dimensions"
                context["confidence"] = "low"
        else:
            context["factor"] = base_factor
            context["source"] = calibration["source"]
            context["confidence"] = "low" if calibration["confidence"] == "low" else "medium"
        context["samplesCount"] = len(context["samples"])
        context["spread"] = round(own["spread"], 5) if own is not None else None
        context["localScale"] = context.get("localScale")
    calibration["views"] = view_contexts
    return calibration, used_segments, matches, selected_candidates


def samples_from(selected, text_items):
    samples = []
    for item_index, candidate in selected.items():
        if candidate is None:
            continue
        samples.append({
            "itemIndex": item_index,
            "segIndex": candidate["segIndex"],
            "lengthPt": candidate["lengthPt"],
            "factor": candidate["factor"],
            "value": text_items[item_index]["value"],
        })
    return samples


def point_in_rect(point, rect, pad=0.0):
    return (rect[0] - pad <= point[0] <= rect[2] + pad) and (rect[1] - pad <= point[1] <= rect[3] + pad)
