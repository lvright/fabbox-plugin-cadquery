"""
从阶段 B 的视图 PNG 或 DXF 视图 JSON 提取闭合 2D 轮廓（mm）。

extrude_profile / revolve_profile 的通用辅助：

* DXF/DWG 矢量视图直接使用 ``profilePointsMm`` + 圆 + 型腔；闭合/降级语义与
HATCH 材料区域原样传递。
* PNG 视图：阈值化裁剪图，取最大外轮廓，用视图的 widthMm/heightMm 把像素换算成毫米。

``hatchMode=material`` 让剖视图从外轮廓切换到 HATCH 材料轮廓（空腔成为型腔候选）
"""
import json
import math
import os
import re
import sys
import traceback

MARKER = "FABBOX_PROFILE_RESULT "


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: drawing_profile.py <json-config>")
    config = json.loads(sys.argv[1])
    views_json = config.get("viewsJson")
    output_dir = config.get("outputDir")
    if not views_json or not os.path.isfile(views_json):
        raise SystemExit("视图 JSON 不存在：" + str(views_json))
    os.makedirs(output_dir, exist_ok=True)
    with open(views_json, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    views = payload.get("views") or []
    if not views:
        raise SystemExit("视图 JSON 里没有 views")
    index = int(config.get("viewIndex") or 1)
    if index < 1 or index > len(views):
        index = max(range(1, len(views) + 1), key=lambda item: views[item - 1].get("widthMm", 0) * views[item - 1].get("heightMm", 0))
    selected_index = index
    view = views[selected_index - 1]
    # DXF/DWG 提取已直接给出矢量轮廓点与原生圆。
    if view.get("profilePointsMm") and not config.get("png"):
        outer_points = [[float(x), float(y)] for x, y in view["profilePointsMm"]]
        if len(outer_points) < 3:
            raise SystemExit("DXF 视图 profilePointsMm 点数不足")
        hatch_regions = view.get("hatchRegions") or []
        hatch_model = view.get("hatchModel") or {}
        hatch_mode = str(config.get("hatchMode") or "outer").strip().lower()
        profile_used = "outer"
        points = outer_points
        if hatch_mode == "material":
            material = hatch_model.get("materialProfileMm") or []
            if len(material) >= 3:
                points = [[float(x), float(y)] for x, y in material]
                profile_used = "hatch-material"
        # 回退到 circles 时必须排除外圆，否则圆盘会被挖掉整个外形
        holes = [item for item in (view.get("holes") or view.get("circles") or []) if item.get("role") != "outer"]
        for hole in holes:
            hole.setdefault("confidence", "high")
            hole.setdefault("source", "native")
        pockets = view.get("pockets") or []
        if profile_used == "hatch-material":
            pockets = list(hatch_model.get("voidRegionsMm") or []) + list(hatch_model.get("materialHolesMm") or [])
        area = 0.0
        for i in range(len(points)):
            x1, y1 = points[i]
            x2, y2 = points[(i + 1) % len(points)]
            area += x1 * y2 - x2 * y1
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        stem = re.sub(r"[^\w\u4e00-\u9fa5.-]+", "_", os.path.splitext(os.path.basename(views_json))[0])
        out_path = os.path.join(output_dir, stem + "-v" + str(selected_index) + "-profile.json")
        closed_value = view.get("profileClosed")
        profile_closed = True if closed_value is None else bool(closed_value)
        section_thickness = None
        for region in hatch_regions:
            if region.get("solid") and region.get("meanWidthMm"):
                section_thickness = region["meanWidthMm"]
                break
        if section_thickness is None and hatch_regions:
            section_thickness = hatch_regions[0].get("meanWidthMm")
        warnings = ["来自 DXF 矢量的外轮廓 + 圆孔候选 + 内环 pocket 候选；复杂外形需人工复核"]
        if profile_used == "hatch-material":
            warnings.append("剖面建模：使用 HATCH 材料轮廓 + %d 个空腔/内孔候选；原始外轮廓保留在 outerPointsMm" % len(pockets))
        elif hatch_mode == "material":
            warnings.append("hatchMode=material 但该视图没有可用 HATCH 材料轮廓，已回退外轮廓")
        elif hatch_model and view.get("viewKind") == "section":
            warnings.append("检测到剖面 HATCH（覆盖率 %s%%）：可传 hatchMode=material 用材料轮廓 + 空腔建模" % (
                hatch_model.get("coveragePct")))
        if not profile_closed:
            warnings.append("外轮廓未闭合：来源 %s，开口端点 %s 个；当前为降级轮廓，拉伸前请先做几何清理或人工确认" % (
                view.get("profileSource") or "unknown", view.get("openEnds", 0)))
        result = {
            "file": payload.get("file") or os.path.basename(views_json),
            "viewIndex": selected_index,
            "png": None,
            "widthMm": float(view.get("widthMm") or 0),
            "heightMm": float(view.get("heightMm") or 0),
            "pointsMm": points,
            "outerPointsMm": outer_points,
            "areaMm2": round(abs(area) / 2, 3),
            "bboxMm": [round(max(xs) - min(xs), 3), round(max(ys) - min(ys), 3)],
            "contourCount": 1,
            "viewKind": view.get("viewKind"),
            "profileUsed": profile_used,
            "profileClosed": profile_closed,
            "profileSource": view.get("profileSource") or "vector",
            "openEnds": int(view.get("openEnds") or 0),
            "maxGapMm": view.get("maxGapMm"),
            "suggestedToleranceMm": view.get("suggestedToleranceMm"),
            "hatchRegions": hatch_regions,
            "hatchModel": hatch_model or None,
            "sectionThicknessMm": section_thickness,
            "holes": holes,
            "pockets": pockets,
            "slots": [],
            "warnings": warnings,
        }
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=1)
        print(MARKER + json.dumps({"ok": True, "output": out_path, "viewIndex": selected_index, "points": len(points), "areaMm2": result["areaMm2"], "bboxMm": result["bboxMm"], "profileClosed": profile_closed, "profileUsed": profile_used, "profileSource": result["profileSource"], "openEnds": result["openEnds"], "suggestedToleranceMm": result["suggestedToleranceMm"], "hatchRegions": len(hatch_regions), "sectionThicknessMm": section_thickness, "holes": len(holes), "pockets": len(pockets), "slots": 0, "warnings": result["warnings"]}, ensure_ascii=False))
        return
    png = config.get("png") or view.get("png")
    if not png:
        raise SystemExit("视图没有 PNG")
    if not os.path.isabs(png):
        png = os.path.join(os.path.dirname(os.path.abspath(views_json)), png)
    if not os.path.isfile(png):
        raise SystemExit("视图 PNG 不存在：" + png)

    import cv2
    import numpy as np
    image = cv2.imread(png, cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise SystemExit("无法读取 PNG：" + png)
    mask = (image < 200).astype(np.uint8) * 255
    # 闭合抗锯齿/虚线造成的小缺口
    kernel = np.ones((3, 3), np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        raise SystemExit("视图里没有找到轮廓")
    external = [contour for index, contour in enumerate(contours) if hierarchy is None or hierarchy[0][index][3] == -1]
    if not external:
        raise SystemExit("视图里没有外轮廓")
    contour = max(external, key=cv2.contourArea)
    perimeter = cv2.arcLength(contour, True)
    epsilon = max(0.5, perimeter * 0.004)
    approx = cv2.approxPolyDP(contour, epsilon, True)
    height, width = image.shape[:2]
    width_mm = float(view.get("widthMm") or 0)
    height_mm = float(view.get("heightMm") or 0)
    warnings = []
    if width_mm <= 0 or height_mm <= 0:
        raise SystemExit("视图尺寸无效，不能换算 mm")
    scale_x = width_mm / width
    scale_y = height_mm / height
    mm_per_px = (scale_x + scale_y) / 2
    points = []
    for point in approx.reshape(-1, 2):
        x_mm = float(point[0]) / width * width_mm
        y_mm = (1 - float(point[1]) / height) * height_mm
        points.append([round(x_mm, 3), round(y_mm, 3)])
    if len(points) < 3:
        raise SystemExit("轮廓点太少")
    area = 0.0
    for i in range(len(points)):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % len(points)]
        area += x1 * y2 - x2 * y1
    area = abs(area) / 2
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    holes = []
    slots = []
    outer_index = next((index for index, item in enumerate(contours) if item is contour), None)
    if outer_index is not None and hierarchy is not None:
        for index, child in enumerate(contours):
            if hierarchy[0][index][3] != outer_index:
                continue
            area_px = cv2.contourArea(child)
            if area_px <= 1.0:
                continue
            perimeter_px = cv2.arcLength(child, True)
            circularity = 4 * math.pi * area_px / (perimeter_px * perimeter_px) if perimeter_px > 0 else 0
            rect = cv2.minAreaRect(child)
            (cx, cy), (rw, rh), angle = rect
            cx_mm = cx / width * width_mm
            cy_mm = (1 - cy / height) * height_mm
            rw_mm = abs(rw) * mm_per_px
            rh_mm = abs(rh) * mm_per_px
            area_mm2 = area_px * mm_per_px * mm_per_px
            extent = area_px / max(1.0, abs(rw) * abs(rh))
            if min(rw_mm, rh_mm) < 0.6 or area_mm2 < 0.15 or extent < 0.2:
                continue
            if circularity >= 0.72 and max(rw_mm, rh_mm) / max(0.01, min(rw_mm, rh_mm)) <= 1.35:
                confidence = "high" if circularity >= 0.85 else ("medium" if circularity >= 0.65 else "low")
                holes.append({
                    "x": round(cx_mm, 3), "y": round(cy_mm, 3),
                    "diameter": round((rw_mm + rh_mm) / 2, 3),
                    "areaMm2": round(area_mm2, 3),
                    "confidence": confidence,
                })
            else:
                confidence = "high" if extent >= 0.55 and min(rw_mm, rh_mm) >= 1.0 else ("medium" if extent >= 0.38 else "low")
                slots.append({
                    "x": round(cx_mm, 3), "y": round(cy_mm, 3),
                    "length": round(max(rw_mm, rh_mm), 3), "width": round(min(rw_mm, rh_mm), 3),
                    "angle": round(angle, 2),
                    "areaMm2": round(area_mm2, 3),
                    "confidence": confidence,
                })
    # 用视图里的尺寸标注核对孔径；对不上的降低置信度。
    dimension_values = []
    for text_item in view.get("texts") or []:
        raw = str(text_item.get("text") or "")
        for match in re.finditer(r"(?:Ø|Φ|φ)\s*(\d+(?:\.\d+)?)", raw):
            dimension_values.append(float(match.group(1)))
        for match in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:x|×|\*)\s*(?:Ø|Φ|φ)\s*(\d+(?:\.\d+)?)", raw):
            dimension_values.append(float(match.group(2)))
    levels = ["low", "medium", "high"]
    for hole in holes:
        matched = next((value for value in dimension_values if abs(value - hole["diameter"]) <= max(0.25, hole["diameter"] * 0.06)), None)
        hole["dimensionMatched"] = matched is not None
        if matched is not None:
            hole["matchedText"] = "Ø" + str(matched)
            if hole["confidence"] != "high":
                hole["confidence"] = "high"
        else:
            index = levels.index(hole["confidence"]) if hole["confidence"] in levels else 0
            hole["confidence"] = levels[max(0, index - 1)]
    linear_values = []
    for text_item in view.get("texts") or []:
        raw = str(text_item.get("text") or "")
        for match in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", raw):
            try:
                linear_values.append(float(match.group(1)))
            except ValueError:
                pass
    for slot in slots:
        matched = any(
            abs(value - slot["length"]) <= max(0.3, slot["length"] * 0.05)
            or abs(value - slot["width"]) <= max(0.3, slot["width"] * 0.05)
            for value in linear_values
        )
        slot["dimensionMatched"] = matched
        if not matched:
            index = levels.index(slot["confidence"]) if slot["confidence"] in levels else 0
            slot["confidence"] = levels[max(0, index - 1)]
    if holes or slots:
        warnings.append("内轮廓已作为孔/槽候选：" + str(len(holes)) + " 孔 / " + str(len(slots)) + " 槽；已用标注直径校验，未匹配的孔置信度降级，仍需人工核对")
    result = {
        "file": payload.get("file") or os.path.basename(views_json),
        "viewIndex": selected_index,
        "png": os.path.abspath(png),
        "widthMm": width_mm,
        "heightMm": height_mm,
        "pointsMm": points,
        "areaMm2": round(area, 3),
        "bboxMm": [round(max(xs) - min(xs), 3), round(max(ys) - min(ys), 3)],
        "contourCount": len(contours),
        "holes": holes,
        "slots": slots,
        "warnings": warnings,
    }
    stem = re.sub(r"[^\w\u4e00-\u9fa5.-]+", "_", os.path.splitext(os.path.basename(views_json))[0])
    out_path = os.path.join(output_dir, stem + "-v" + str(selected_index) + "-profile.json")
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=1)
    print(MARKER + json.dumps({
        "ok": True,
        "output": out_path,
        "viewIndex": selected_index,
        "points": len(points),
        "areaMm2": result["areaMm2"],
        "bboxMm": result["bboxMm"],
        "holes": len(holes),
        "slots": len(slots),
        "holeConfidence": {level: sum(1 for item in holes if item.get("confidence") == level) for level in ("high", "medium", "low")},
        "slotConfidence": {level: sum(1 for item in slots if item.get("confidence") == level) for level in ("high", "medium", "low")},
        "warnings": warnings,
    }, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=2)}, ensure_ascii=False))
        sys.exit(1)
