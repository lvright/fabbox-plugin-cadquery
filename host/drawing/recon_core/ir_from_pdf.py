"""
PDF 工程图 → CAD-IR v1（cad-ir/v1）。

用法：
python3 ir_from_pdf.py --input X.pdf --outdir D [--page 1] [--no-crops]

产物：
D/ir.json                 CAD-IR v1
D/views/<viewid>.png      视图裁剪 PNG（含尺寸线，便于人工核对）
D/meta.json               页级提取元信息

关键设计见 NOTES.md：几何/坐标一律真实毫米；每条视图记录自己的校准来源与置信度；
校准失败不静默按 1:1，而是写 warnings 且 confidence=low
"""
import argparse
import hashlib
import json
import math
import os
import sys
import time
import traceback

MM_PER_PT = 25.4 / 72.0

here = os.path.dirname(os.path.abspath(__file__))
if here not in sys.path:
    sys.path.insert(0, here)
common = os.path.abspath(os.path.join(here, "..", "common"))
if common not in sys.path:
    sys.path.insert(0, common)

import fitz  # noqa: E402

from pdfgeom import (MM_PER_PT as MM_PER_PT, PT_PER_MM, page_primitives,
                     rect_area, rect_contains_point, rect_center)  # noqa: E402
from sheetmeta import detect_sheet, frame_lines_to_exclude  # noqa: E402
from viewsplit import (assign_segments_to_views, refine_view_box,
                       split_views, tighten_view_box)  # noqa: E402
from textparse import (classify_labels, describe_dimension, dimension_value,
                       find_local_scales)  # noqa: E402
from calibrate import calibrate_page  # noqa: E402
from geometry import build_view_geometry  # noqa: E402
import viewroles  # noqa: E402

MARKER = "PDF_IR_RESULT "
SCHEMA = "cad-ir/v1"
ROLE_KINDS = {"linear", "diameter", "radius", "angle", "thread", "unknown"}


def r(value, digits=4):
    if value is None:
        return None
    return round(float(value), digits)


def view_point(x_pt, y_pt, bbox_pt, factor):
    """
    PDF pt → 视图局部 mm（bbox 左下角为原点，y 向上）。

    factor 为「真实毫米 / PDF 纸张毫米」，因此 pt→mm 还需 × MM_PER_PT
    """
    mm_per_pt = factor * MM_PER_PT
    return [(x_pt - bbox_pt[0]) * mm_per_pt,
            (bbox_pt[3] - y_pt) * mm_per_pt]


def page_point(x_pt, y_pt, page_height_pt, factor):
    mm_per_pt = factor * MM_PER_PT
    return [x_pt * mm_per_pt, (page_height_pt - y_pt) * mm_per_pt]


def inside(bbox, x, y, pad=0.0):
    return (bbox[0] - pad <= x <= bbox[2] + pad and bbox[1] - pad <= y <= bbox[3] + pad)


def segment_in_view(segment, bbox, pad):
    xs = (segment["x1"], segment["x2"])
    ys = (segment["y1"], segment["y2"])
    return (min(xs) >= bbox[0] - pad and max(xs) <= bbox[2] + pad and
            min(ys) >= bbox[1] - pad and max(ys) <= bbox[3] + pad)


def extract_page(pdf_path, page_index=0, outdir=None, make_crops=True, max_views=16):
    started = time.time()
    document = fitz.open(pdf_path)
    if page_index < 0 or page_index >= len(document):
        raise SystemExit("页码越界：%d（共 %d 页）" % (page_index + 1, len(document)))
    page = document[page_index]
    prims = page_primitives(page)
    sheet = detect_sheet(prims)
    warnings = list(sheet.get("warnings") or [])
    text_items = classify_labels(prims["labels"])
    frame_excluded = frame_lines_to_exclude(prims, sheet)
    width_pt, height_pt = prims["widthPt"], prims["heightPt"]

    # 表格页：整页判为 table，不产 3D 视图 ----
    if sheet["isTablePage"]:
        raw_views = [{"bboxPt": sheet.get("tableRect") or sheet["outerFrame"],
                      "widthClassPt": None, "componentCount": 1, "coverage": 1.0,
                      "fallback": False}]
        split_info = {"width": None, "candidateWidths": [], "clusterCount": 1}
    else:
        raw_views, split_info = split_views(prims, sheet, frame_excluded, warnings)
        exclude_rects = list(sheet.get("excludeRects") or [])
        for view in raw_views:
            refine_view_box(prims, view, exclude_rects, frame_excluded)
            tighten_view_box(prims, view, split_info.get("width"), exclude_rects, frame_excluded)
        raw_views = raw_views[:max_views]

    # 校准 ----
    contour_width = split_info.get("width")
    if contour_width is None:
        classes = sorted({segment["w"] for segment in prims["segments"]})
        contour_width = max(classes) if classes else 0.48
    calibration, used_segments, matches, selected = calibrate_page(
        prims, sheet, text_items, raw_views, contour_width, frame_excluded, warnings)
    page_factor = calibration.get("realPerPaper")
    page_confidence = calibration.get("confidence", "low")
    page_source = calibration.get("source", "none")
    if page_factor is None:
        # 理论上 calibrate_page 总会给兜底值；这里做最后保险
        page_factor = MM_PER_PT
        warnings.append("校准器未返回比例，按 1pt=0.3528mm 兜底（不可信）")
    paper_mm_per_pt = page_factor * MM_PER_PT

    # 分类线宽
    widths = sorted({round(segment["w"], 3) for segment in prims["segments"]})
    contour_classes = [width for width in widths if abs(width - contour_width) <= max(0.03, contour_width * 0.08)] \
        if contour_width else widths
    hidden_classes = [width for width in widths
                      if contour_width and 0.30 * contour_width <= width <= 0.95 * contour_width
                      and width not in contour_classes and width >= 0.15]

    # 视图角色 ----
    temp_views = []
    for view in raw_views:
        item = dict(view)
        item["bboxPt"] = list(view["bboxPt"])
        item["labels"] = []
        item["hatch"] = None
        temp_views.append(item)
    page_type = viewroles.infer_roles(temp_views, text_items, sheet, warnings)
    for index, view in enumerate(raw_views):
        view["role"] = temp_views[index]["role"]
        view["roleConfidence"] = temp_views[index]["roleConfidence"]
        view["viewKind"] = temp_views[index]["viewKind"]
        view["labels"] = temp_views[index]["labels"]
        view["alignment"] = temp_views[index].get("alignment")
    role_warnings = [warning for warning in warnings if "视图角色" in warning]
    if role_warnings:
        warnings = [warning for warning in warnings if "视图角色" not in warning]
    # 视图局部比例标注
    local_scales = find_local_scales(text_items, sheet.get("titleBlockRect"), math.hypot(width_pt, height_pt))
    calibration_by_view = calibration.get("views") or []

    # 尺寸归属（每个尺寸只归给一个视图） ----
    dimension_owner = assign_dimensions_to_views(text_items, raw_views, selected)
    # 组装每个视图 ----
    assignments = assign_segments_to_views(prims, raw_views, frame_excluded, list(sheet.get("excludeRects") or []))
    views_ir = []
    view_crops = []
    for view_index, view in enumerate(raw_views):
        view_started = time.time()
        bbox = view["bboxPt"]
        context = calibration_by_view[view_index] if view_index < len(calibration_by_view) else {}
        factor = context.get("factor") or page_factor
        view_confidence = context.get("confidence") or page_confidence
        view_source = context.get("source") or page_source
        view_warnings = []
        if view.get("fallback"):
            view_warnings.append("视图切分回退为整页内容区（未识别出独立视图）")
        view_mm_per_pt = factor * MM_PER_PT
        width_mm = (bbox[2] - bbox[0]) * view_mm_per_pt
        height_mm = (bbox[3] - bbox[1]) * view_mm_per_pt
        if width_mm < 0.5 or height_mm < 0.5:
            view_warnings.append("视图尺寸异常小（%.2fx%.2f mm）" % (width_mm, height_mm))
        # 视图局部比例标注
        local_scale = None
        for item in local_scales:
            if inside(bbox, item["center"][0], item["center"][1], pad=max(20.0, (bbox[3] - bbox[1]) * 0.1)):
                local_scale = item
                break
        if local_scale and context.get("localScale"):
            local_scale = context["localScale"]
        # 轮廓与细线 ----
        raw_indices = assignments[view_index]
        contour_segments = []
        hidden_segments = []
        for index in raw_indices:
            segment = prims["segments"][index]
            if any(abs(segment["w"] - width) <= max(0.03, width * 0.08) for width in contour_classes):
                contour_segments.append(segment)
            elif any(abs(segment["w"] - width) <= 0.03 for width in hidden_classes):
                if index not in used_segments:
                    hidden_segments.append(segment)
        native_circles = [circle for circle in prims["nativeCircles"]
                          if inside(bbox, circle["cx"], circle["cy"], pad=1.0)]
        thin_in_view = [prims["segments"][index] for index in assignments[view_index]
                        if index not in used_segments]
        geometry_raw = build_view_geometry(contour_segments, thin_in_view, native_circles, bbox)
        hatch = geometry_raw["hatch"]
        hatch_score = hatch.get("score", 0.0)
        if hatch_score >= 0.6 and view["role"] not in ("section", "table"):
            view["role"] = "section"
            view["roleConfidence"] = max(view.get("roleConfidence", 0.0), 0.6)
            view["viewKind"] = "section"

        def to_view(x, y):
            return [r((x - bbox[0]) * view_mm_per_pt), r((bbox[3] - y) * view_mm_per_pt)]

        # 线段（合并后的轮廓线 + 未吸收的细线）
        segments_ir = []
        segment_widths = []
        for line in geometry_raw["lines"]:
            p1 = to_view(line["x1"], line["y1"])
            p2 = to_view(line["x2"], line["y2"])
            segments_ir.append([p1[0], p1[1], p2[0], p2[1]])
            segment_widths.append(round(line["w"], 3))
        for segment in hidden_segments:
            if abs(segment["w"] - (contour_width or 0)) <= 1e-6:
                continue
            p1 = to_view(segment["x1"], segment["y1"])
            p2 = to_view(segment["x2"], segment["y2"])
            length = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
            if length < 0.25:
                continue
            segments_ir.append([p1[0], p1[1], p2[0], p2[1]])
            segment_widths.append(round(segment["w"], 3))
        # 圆与圆弧
        circles_ir = []
        for circle in geometry_raw["circles"]:
            center = to_view(circle["cx"], circle["cy"])
            confidence = 0.95 if circle.get("source") == "native" else (
                0.85 if circle.get("rms", 1.0) <= 0.05 else 0.6)
            circles_ir.append({"cx": center[0], "cy": center[1],
                               "r": r(circle["r"] * view_mm_per_pt, 3),
                               "diameter": r(circle["r"] * 2 * view_mm_per_pt, 3),
                               "source": circle.get("source", "fit"),
                               "confidence": confidence})
        arcs_ir = []
        for arc in geometry_raw["arcs"]:
            center = to_view(arc["cx"], arc["cy"])
            confidence = 0.9 if arc.get("rms", 1.0) <= 0.05 else 0.65
            arcs_ir.append({"cx": center[0], "cy": center[1],
                            "r": r(arc["r"] * view_mm_per_pt, 3),
                            "a0": r(arc["a0"], 2), "a1": r(arc["a1"], 2),
                            "sweepDeg": arc.get("sweepDeg"),
                            "source": "fit",
                            "confidence": confidence})
        # 闭合环
        loops_ir = []
        for loop in geometry_raw["loops"]:
            points = []
            for x, y in loop["points"]:
                converted = to_view(x, y)
                if points and abs(points[-1][0] - converted[0]) < 1e-4 and abs(points[-1][1] - converted[1]) < 1e-4:
                    continue
                points.append(converted)
            if len(points) < 3:
                continue
            loops_ir.append({
                "points": points,
                "kind": "outer" if loop["kind"] == "outer" else "inner",
                "closed": True,
                "areaMm2": r(loop["areaPt2"] * view_mm_per_pt * view_mm_per_pt, 3),
                "source": "trace",
            })
        outer_loops = [loop for loop in loops_ir if loop["kind"] == "outer"]
        inner_loops = [loop for loop in loops_ir if loop["kind"] == "inner"]
        if not loops_ir:
            view_warnings.append("未追踪到闭合轮廓（可能轮廓开口/线宽分类不足）")
        if geometry_raw["openEdgeCount"] > 0 and not loops_ir:
            view_warnings.append("存在 %d 条未闭合轮廓边" % geometry_raw["openEdgeCount"])
        # 尺寸
        dimensions_ir = []
        for item_index, item in enumerate(text_items):
            if item.get("token") != "dimension":
                continue
            if dimension_owner.get(item_index) != view_index:
                continue
            candidate = selected.get(item_index)
            kind = item.get("kind", "linear")
            schema_kind = kind if kind in ROLE_KINDS else "linear"
            value = dimension_value(item)
            center = item["center"]
            entry = {
                "kind": schema_kind,
                "textKind": kind,
                "text": item.get("text"),
                "valueMm": r(value, 3),
                "unit": "mm",
                "position": to_view(center[0], center[1]),
                "between": None,
                "count": item.get("count"),
                "note": item.get("note") or "",
                "confidence": 0.45,
            }
            if kind == "pitch":
                entry["pitchCount"] = item.get("count")
                entry["pitchTotalMm"] = r(value, 3)
                if item.get("value") is not None:
                    entry["valueMm"] = r(item["value"], 3)
            if candidate is not None and kind in ("linear", "diameter"):
                p1 = (candidate["bbox"][0], candidate["bbox"][3])
                p2 = (candidate["bbox"][2], candidate["bbox"][1])
                entry["between"] = [to_view(*p1), to_view(*p2)]
                entry["measuredMm"] = r(candidate["lengthPt"] * view_mm_per_pt, 3)
                if entry["valueMm"]:
                    entry["errorMm"] = r(entry["measuredMm"] - entry["valueMm"], 3)
                base = 0.75
                if candidate.get("tips", 0) >= 2:
                    base = 0.9
                elif candidate.get("tips", 0) == 1:
                    base = 0.82
                if view_confidence == "high":
                    base = min(0.95, base + 0.04)
                elif view_confidence == "low":
                    base = min(base, 0.55)
                entry["confidence"] = round(base, 2)
            elif kind in ("radius", "angle", "thread", "chamfer", "thickness"):
                entry["confidence"] = 0.65 if view_confidence != "low" else 0.4
            dimensions_ir.append(entry)
        dimensions_ir.sort(key=lambda item: -item["confidence"])
        # 视图文本
        texts_ir = []
        pad_pt = 2.5 / max(paper_mm_per_pt, 1e-6)
        for label in prims["labels"]:
            cx, cy = rect_center(label["bbox"])
            if inside(bbox, cx, cy, pad=pad_pt):
                texts_ir.append({
                    "text": label["text"],
                    "x": r((cx - bbox[0]) * factor, 3),
                    "y": r((bbox[3] - cy) * factor, 3),
                    "heightMm": r(label["size"] * view_mm_per_pt, 3),
                    "sizePt": label["size"],
                    "dir": list(label["dir"]),
                })
        view_ir = {
            "id": "v%d" % (view_index + 1),
            "role": view.get("role", "unknown"),
            "roleConfidence": round(float(view.get("roleConfidence") or 0.2), 2),
            "bboxMm": [0.0, 0.0, r(width_mm, 3), r(height_mm, 3)],
            "bboxPt": [r(value, 3) for value in bbox],
            "segments": segments_ir,
            "segmentWidthsPt": segment_widths,
            "arcs": arcs_ir,
            "circles": circles_ir,
            "loops": loops_ir,
            "texts": texts_ir,
            "dimensions": dimensions_ir,
            "hatch": {"score": hatch_score,
                      "areaMm2": r(width_mm * height_mm * hatch_score * 0.5, 2),
                      "count": hatch.get("count", 0),
                      "angle": hatch.get("angle")},
            "viewKind": view.get("viewKind", "outline"),
            "calibration": {
                "source": view_source,
                "samples": int(context.get("samplesCount") or 0),
                "confidence": view_confidence,
                "realPerPaper": r(factor, 6),
                "mmPerPt": r(factor * MM_PER_PT, 6),
                "plotScale": calibration.get("plotScale"),
                "spread": context.get("spread"),
                "localScale": (local_scale.get("text") if isinstance(local_scale, dict) else None),
            },
            "geometryStats": geometry_raw["stats"],
            "componentCount": view.get("componentCount"),
            "widthClassPt": view.get("widthClassPt"),
            "warnings": view_warnings,
        }
        views_ir.append(view_ir)
        # 裁剪 PNG
        if make_crops and outdir:
            try:
                margin_pt = 12.0 / max(paper_mm_per_pt, 1e-6)  # 约 12mm 纸面留白
                clip = fitz.Rect(max(0, bbox[0] - margin_pt), max(0, bbox[1] - margin_pt),
                                 min(width_pt, bbox[2] + margin_pt), min(height_pt, bbox[3] + margin_pt))
                pix = page.get_pixmap(matrix=fitz.Matrix(3, 3), clip=clip, alpha=False)
                crops_dir = os.path.join(outdir, "views")
                os.makedirs(crops_dir, exist_ok=True)
                filename = "v%d.png" % (view_index + 1)
                pix.save(os.path.join(crops_dir, filename))
                view_crops.append({"view": "v%d" % (view_index + 1), "file": "views/" + filename,
                                   "clipPt": [r(v, 2) for v in (clip.x0, clip.y0, clip.x1, clip.y1)]})
            except Exception as exc:  # pragma: no cover
                view_warnings.append("视图裁剪失败：%s" % str(exc)[:120])

    # 页面文本（排除标题栏/表格区域） ----
    exclude_rects = list(sheet.get("excludeRects") or [])
    page_texts = []
    for label in prims["labels"]:
        cx, cy = rect_center(label["bbox"])
        if any(rect_contains_point(rect, (cx, cy), pad=1.0) for rect in exclude_rects):
            continue
        point = page_point(cx, cy, height_pt, page_factor)
        page_texts.append({
            "text": label["text"],
            "x": r(point[0], 3),
            "y": r(point[1], 3),
            "heightMm": r(label["size"] * paper_mm_per_pt, 3),
            "sizePt": label["size"],
            "dir": list(label["dir"]),
        })
    # 顶层 IR ----
    title = sheet.get("title") or {}
    calibration_ir = {
        "mmPerUnit": 1.0,
        "source": page_source,
        "samples": int(calibration.get("samples") or 0),
        "confidence": page_confidence,
        "mmPerPt": r(page_factor * MM_PER_PT, 6),
        "realPerPaper": r(page_factor, 6),
        "plotScale": calibration.get("plotScale"),
        "titleScaleText": calibration.get("titleScaleText") or title.get("scaleText"),
        "titleRealPerPaper": calibration.get("titleRealPerPaper"),
        "titleConsistent": calibration.get("titleConsistent"),
        "spread": calibration.get("spread"),
        "trustworthy": calibration.get("trustworthy"),
        "textHeightPt": calibration.get("textHeightPt"),
        "dimensionSamples": calibration.get("samplesDetail") or [],
        "views": [{
            "view": "v%d" % (index + 1),
            "factor": r(context.get("factor"), 6),
            "source": context.get("source"),
            "samples": context.get("samplesCount"),
            "confidence": context.get("confidence"),
            "spread": context.get("spread"),
            "localScale": context.get("localScale", {}).get("text") if context.get("localScale") else None,
        } for index, context in enumerate(calibration_by_view)],
    }
    if page_confidence == "low":
        warnings.append("整页校准置信度 low：视图毫米尺寸不可直接用于重建，需人工核对（来源=%s）" % page_source)
    if not calibration.get("trustworthy"):
        warnings.append("校准可信度为 false（尺寸样本不足/发散）：重建模块应降级或要求确认")
    ir = {
        "schema": SCHEMA,
        "source": {
            "file": os.path.abspath(pdf_path),
            "kind": "pdf",
            "page": page_index + 1,
            "pageCount": len(document),
            "sha256": hashlib.sha256(open(pdf_path, "rb").read()).hexdigest(),
            "units": "mm",
        },
        "title": {
            "name": title.get("name") or "",
            "drawingNumber": title.get("drawingNumber") or "",
            "material": title.get("material") or "",
            "scaleText": title.get("scaleText") or "",
            "weightG": title.get("weightG"),
            "company": title.get("company") or "",
            "sheetTotal": title.get("sheetTotal"),
            "sheetIndex": title.get("sheetIndex"),
        },
        "calibration": calibration_ir,
        "page": {
            "widthMm": r(width_pt * paper_mm_per_pt, 3),
            "heightMm": r(height_pt * paper_mm_per_pt, 3),
            "paperWidthMm": r(width_pt * MM_PER_PT, 3),
            "paperHeightMm": r(height_pt * MM_PER_PT, 3),
            "widthPt": r(width_pt, 3),
            "heightPt": r(height_pt, 3),
        },
        "views": views_ir,
        "bom": sheet.get("bom") or [],
        "texts": page_texts,
        "warnings": warnings,
        "pageType": page_type,
        "extractInfo": {
            "elapsedMs": None,
            "splitWidthPt": split_info.get("width"),
            "splitCandidates": split_info.get("candidateWidths"),
            "projection": "first-angle(assumed)",
            "crops": view_crops,
        },
    }
    ir["extractInfo"]["elapsedMs"] = int((time.time() - started) * 1000)
    document.close()
    return ir


def bbox_distance(bbox, x, y):
    dx = max(bbox[0] - x, 0.0, x - bbox[2])
    dy = max(bbox[1] - y, 0.0, y - bbox[3])
    return math.hypot(dx, dy)


def assign_dimensions_to_views(text_items, views, selected):
    """
    尺寸文字 → 唯一视图：优先用尺寸线 bbox，其次用文字位置，按距离取最近
    """
    owner = {}
    for item_index, item in enumerate(text_items):
        if item.get("token") != "dimension":
            continue
        candidate = selected.get(item_index)
        if candidate is not None:
            bbox = candidate["bbox"]
            px = (bbox[0] + bbox[2]) / 2.0
            py = (bbox[1] + bbox[3]) / 2.0
            tolerance = 30.0
        else:
            px, py = item["center"]
            tolerance = 90.0
        best = None
        for view_index, view in enumerate(views):
            distance = bbox_distance(view["bboxPt"], px, py)
            if distance <= tolerance and (best is None or distance < best[0]):
                best = (distance, view_index)
        if best is not None:
            owner[item_index] = best[1]
    return owner


def main(argv=None):
    parser = argparse.ArgumentParser(description="PDF 工程图 → cad-ir/v1")
    parser.add_argument("--input", required=True, help="输入 PDF")
    parser.add_argument("--outdir", default=None, help="输出目录（默认 PDF 同目录同名 _ir）")
    parser.add_argument("--page", type=int, default=1, help="页码（1 起）")
    parser.add_argument("--no-crops", action="store_true", help="不输出视图裁剪 PNG")
    parser.add_argument("--max-views", type=int, default=16)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    pdf_path = os.path.abspath(args.input)
    if not os.path.isfile(pdf_path):
        raise SystemExit("输入 PDF 不存在：%s" % pdf_path)
    outdir = args.outdir or os.path.splitext(pdf_path)[0] + "_ir"
    os.makedirs(outdir, exist_ok=True)
    try:
        ir = extract_page(pdf_path, args.page - 1, outdir,
                          make_crops=not args.no_crops, max_views=args.max_views)
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc),
                                   "trace": traceback.format_exc(limit=3)}, ensure_ascii=False))
        raise
    # 校验 + 写盘
    try:
        from ir_utils import validate_ir, write_json
        problems = validate_ir(ir)
        if problems:
            ir["warnings"].append("IR 契约校验问题：" + "；".join(problems[:5]))
        write_json(os.path.join(outdir, "ir.json"), ir)
    except ImportError:
        with open(os.path.join(outdir, "ir.json"), "w", encoding="utf-8") as handle:
            json.dump(ir, handle, ensure_ascii=False, indent=1)
    meta = {
        "file": ir["source"]["file"],
        "page": ir["source"]["page"],
        "pageType": ir["pageType"],
        "title": ir["title"],
        "calibration": {key: ir["calibration"][key] for key in
                        ("source", "confidence", "realPerPaper", "mmPerPt", "samples",
                         "plotScale", "titleConsistent", "trustworthy")},
        "views": [{"id": view["id"], "role": view["role"], "roleConfidence": view["roleConfidence"],
                   "viewKind": view["viewKind"],
                   "sizeMm": [view["bboxMm"][2], view["bboxMm"][3]],
                   "segments": len(view["segments"]), "circles": len(view["circles"]),
                   "loops": [len([loop for loop in view["loops"] if loop["kind"] == "outer"]),
                             len([loop for loop in view["loops"] if loop["kind"] == "inner"])],
                   "dimensions": len(view["dimensions"]),
                   "calibration": view["calibration"]} for view in ir["views"]],
        "bomCount": len(ir["bom"]),
        "texts": len(ir["texts"]),
        "warnings": ir["warnings"],
        "elapsedMs": ir["extractInfo"]["elapsedMs"],
    }
    with open(os.path.join(outdir, "meta.json"), "w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False, indent=1)
    if not args.quiet:
        print(MARKER + json.dumps({
            "ok": True, "file": pdf_path, "outdir": outdir,
            "pageType": ir["pageType"],
            "views": len(ir["views"]),
            "dimensions": sum(len(view["dimensions"]) for view in ir["views"]),
            "calibration": {"source": ir["calibration"]["source"],
                            "confidence": ir["calibration"]["confidence"],
                            "realPerPaper": ir["calibration"]["realPerPaper"],
                            "samples": ir["calibration"]["samples"]},
            "warnings": len(ir["warnings"]),
            "elapsedMs": ir["extractInfo"]["elapsedMs"],
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
