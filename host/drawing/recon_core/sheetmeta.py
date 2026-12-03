"""
图框 / 标题栏 / 表格 / BOM 识别。

输入 `pdfgeom.page_primitives()` 的原语；输出页面结构信息：
`frameRects`（边框矩形候选）、`titleBlockRect`、`title`（名称/图号/材料/重量/比例）、
`bom`、`tableRect`、`isTablePage`、`excludeRects`（视图切分时要剔除的区域）
"""
import re
from collections import defaultdict

from pdfgeom import (rect_area, rect_center, rect_contains_point, rect_size,
                     union_rect)

SCALE_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)")
DRAWING_NO_RE = re.compile(r"\b([A-Z]{1,4}-[0-9A-Z]{2,}(?:-[0-9A-Z]+){1,4})\b")
DRAWING_NO_RE2 = re.compile(r"\b([0-9]{3}-[A-Z0-9]{4,}(?:-[0-9A-Z]+){0,4})\b")
WEIGHT_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:g|G|克)$")
TITLE_ANCHORS = ("比例", "设计", "校对", "审核", "工艺", "批准", "标准化", "阶段标记",
                 "标记", "处数", "分区", "更改文件号", "签名", "重量", "材料", "图样",
                 "制图", "描图", "日期", "版本", "版次", "单位", "张", "页")
COMPANY_WORDS = ("有限公司", "公司", "股份")
BOM_HEADERS = ("序号", "代号", "名称", "数量", "材料", "重量", "备注", "件号", "图号",
               "单件", "总计", "物料编码", "物料名称", "用量")
BOM_REQUIRED = ("序号", "代号")
TABLE_TITLE_WORDS = ("明细表", "零件明细", "物料清单", "BOM", "汇总表", "清单", "明细")
SHEET_TOTAL_RE = re.compile(r"共\s*(\d+)\s*张")
SHEET_INDEX_RE = re.compile(r"第\s*(\d+)\s*[张页]")


def norm(text):
    return re.sub(r"\s+", "", str(text or ""))


def nearest(values, target, tolerance):
    best = None
    for value in values:
        distance = abs(value - target)
        if distance <= tolerance and (best is None or distance < best[0]):
            best = (distance, value)
    return best[1] if best else None


def linesValue(prims):
    """
    从线段集合提取水平/垂直线（含矩形边），并合并同位置切入段
    """
    horizontals = []
    verticals = []
    for segment in prims["segments"]:
        x1, y1, x2, y2 = segment["x1"], segment["y1"], segment["x2"], segment["y2"]
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        length = (dx * dx + dy * dy) ** 0.5
        if dy <= 0.8 and dx >= 3.0:
            horizontals.append({"pos": (y1 + y2) / 2.0, "a0": min(x1, x2), "a1": max(x1, x2),
                                "len": length, "w": segment["w"]})
        elif dx <= 0.8 and dy >= 3.0:
            verticals.append({"pos": (x1 + x2) / 2.0, "a0": min(y1, y2), "a1": max(y1, y2),
                              "len": length, "w": segment["w"]})

    def merge(lines):
        merged = []
        for line in sorted(lines, key=lambda item: (round(item["pos"], 1), item["a0"])):
            placed = False
            for existing in merged:
                if abs(existing["pos"] - line["pos"]) <= 0.6 and not (line["a1"] < existing["a0"] - 1 or line["a0"] > existing["a1"] + 1):
                    existing["a0"] = min(existing["a0"], line["a0"])
                    existing["a1"] = max(existing["a1"], line["a1"])
                    existing["len"] = existing["a1"] - existing["a0"]
                    placed = True
                    break
            if not placed:
                merged.append(dict(line))
        return merged

    return merge(horizontals), merge(verticals)


def detect_frame_rects(prims, horizontals, verticals):
    """
    识别边框矩形：两条同跨度长横线 + 两条覆盖矩形高度的长竖线
    """
    W, H = prims["widthPt"], prims["heightPt"]
    page_area = W * H
    candidates = []
    long_h = [line for line in horizontals if line["len"] >= max(60.0, W * 0.45)]
    long_v = [line for line in verticals if line["len"] >= max(60.0, H * 0.30)]
    for i in range(len(long_h)):
        for j in range(i + 1, len(long_h)):
            a, b = long_h[i], long_h[j]
            if abs(a["pos"] - b["pos"]) < 20:
                continue
            span = max(a["a1"] - a["a0"], b["a1"] - b["a0"])
            overlap = min(a["a1"], b["a1"]) - max(a["a0"], b["a0"])
            if span <= 0 or overlap < span * 0.75:
                continue
            x0, x1 = max(a["a0"], b["a0"]), min(a["a1"], b["a1"])
            y0, y1 = min(a["pos"], b["pos"]), max(a["pos"], b["pos"])
            if x1 - x0 < 40 or y1 - y0 < 40:
                continue
            left = nearest([v["pos"] for v in long_v], x0, 3.0)
            right = nearest([v["pos"] for v in long_v], x1, 3.0)
            if left is None or right is None:
                continue
            ok = True
            for x in (left, right):
                cover = [v for v in long_v if abs(v["pos"] - x) <= 0.8 and v["a0"] <= y0 + 5 and v["a1"] >= y1 - 5]
                if not cover:
                    ok = False
                    break
            if ok:
                candidates.append([left, y0, right, y1])
    for item in prims["rects"]:
        rect = item["rect"]
        if rect_area(rect) > page_area * 0.02 and rect_size(rect)[0] > 40 and rect_size(rect)[1] > 40:
            candidates.append(list(rect))
    unique = []
    for rect in candidates:
        if not any(all(abs(rect[k] - other[k]) <= 2.0 for k in range(4)) for other in unique):
            unique.append(rect)
    unique.sort(key=lambda rect: rect_area(rect), reverse=True)
    return unique


def detect_title_block(prims, frame):
    """
    标题栏：右下角锚点按 y 聚类的最大簇；右/底贴图框边
    """
    if not frame:
        return None, []
    fx0, fy0, fx1, fy1 = frame
    fw, fh = fx1 - fx0, fy1 - fy0
    entries = []
    for label in prims["labels"]:
        text = norm(label["text"])
        if not text:
            continue
        for anchor in TITLE_ANCHORS:
            if text == norm(anchor) or (len(text) <= 10 and norm(anchor) in text):
                entries.append({"label": label, "anchor": anchor})
                break
    entries = [entry for entry in entries
               if entry["label"]["bbox"][1] >= fy0 + fh * 0.45]
    if not entries:
        return [fx0 + fw * 0.55, fy0 + fh * 0.72, fx1, fy1], []
    entries.sort(key=lambda entry: rect_center(entry["label"]["bbox"])[1])
    sizes = sorted(entry["label"]["size"] for entry in entries)
    median_size = sizes[len(sizes) // 2]
    gap_limit = max(18.0, median_size * 1.6)
    clusters = []
    for entry in entries:
        cy = rect_center(entry["label"]["bbox"])[1]
        if clusters and cy - clusters[-1]["maxY"] <= gap_limit:
            clusters[-1]["entries"].append(entry)
            clusters[-1]["maxY"] = max(clusters[-1]["maxY"], cy)
        else:
            clusters.append({"entries": [entry], "maxY": cy})
    clusters.sort(key=lambda cluster: (len(cluster["entries"]), cluster["maxY"]), reverse=True)
    chosen = clusters[0]["entries"]
    rect = union_rect([entry["label"]["bbox"] for entry in chosen])
    size = max(entry["label"]["size"] for entry in chosen)
    pad = size * 1.7
    x0 = max(fx0, rect[0] - pad)
    y0 = max(fy0, rect[1] - pad)
    x1 = rect[2] + pad
    y1 = rect[3] + pad
    if fx1 - x1 <= max(120.0, fw * 0.35):
        x1 = fx1
    else:
        x1 = min(x1, fx1)
    if fy1 - y1 <= max(80.0, fh * 0.15):
        y1 = fy1
    else:
        y1 = min(y1, fy1)
    # 标题栏顶边：取上方最近一条横线
    horizon = [line for line in prims["_horizontals"] if line["a0"] <= x0 + 20 and line["a1"] >= x0 + 20]
    above = [line["pos"] for line in horizon if y0 - 55 <= line["pos"] <= y0 + 2]
    if above:
        y0 = max(above)
    rect = [x0, y0, x1, y1]
    if rect[2] - rect[0] < 40 or rect[3] - rect[1] < 20:
        return [fx0 + fw * 0.55, fy0 + fh * 0.72, fx1, fy1], []
    return rect, chosen


def labels_in_rect(labels, rect):
    if rect is None:
        return []
    return [label for label in labels if rect_contains_point(rect, rect_center(label["bbox"]), pad=0.5)]


def parse_title_fields(prims, title_rect, frame):
    labels = labels_in_rect(prims["labels"], title_rect)
    title = {"name": "", "drawingNumber": "", "material": "", "scaleText": "",
             "weightG": None, "sheetTotal": None, "sheetIndex": None, "company": ""}
    warnings = []
    scale_candidates = []
    for label in labels:
        normalized = norm(label["text"])
        match = SCALE_RE.search(normalized)
        if match:
            try:
                left, right = float(match.group(1)), float(match.group(2))
            except ValueError:
                left = right = 0
            if left > 0 and right > 0 and 0.02 <= right / left <= 50:
                # 比例 A:B = 图纸:实物 → 实物/图纸 = B/A
                scale_candidates.append({"text": match.group(0), "paperPerReal": left / right,
                                         "realPerPaper": right / left, "bbox": label["bbox"],
                                         "size": label["size"]})
        weight = WEIGHT_RE.match(normalized)
        if weight:
            title["weightG"] = float(weight.group(1))
        total = SHEET_TOTAL_RE.search(normalized)
        if total:
            title["sheetTotal"] = int(total.group(1))
        index = SHEET_INDEX_RE.search(normalized)
        if index:
            title["sheetIndex"] = int(index.group(1))
    if scale_candidates:
        scale_candidates.sort(key=lambda item: item["size"], reverse=True)
        title["scaleText"] = scale_candidates[0]["text"]
        title["scaleRealPerPaper"] = round(scale_candidates[0]["realPerPaper"], 6)
        title["scaleBBox"] = [round(v, 2) for v in scale_candidates[0]["bbox"]]
    number_candidates = []
    for label in labels:
        normalized = norm(label["text"]).upper()
        for match in DRAWING_NO_RE.finditer(normalized):
            number_candidates.append((2, label["size"], match.group(1), label["bbox"]))
        for match in DRAWING_NO_RE2.finditer(normalized):
            number_candidates.append((1, label["size"], match.group(1), label["bbox"]))
    if number_candidates:
        number_candidates.sort(key=lambda item: (item[0], item[1], len(item[2])), reverse=True)
        title["drawingNumber"] = number_candidates[0][2]
    material_candidates = []
    for label in labels:
        text = label["text"]
        normalized = norm(text)
        if len(normalized) > 40:
            continue
        if any(norm(anchor) in normalized for anchor in TITLE_ANCHORS):
            continue
        if re.search(r"[,，]\s*T?\d", normalized) or re.search(r"(SUS\d|AL\d|Q\d{3}|T\d\.\d|铜|钢|铝|尼龙|ABS|POM|钛)", normalized, re.I):
            material_candidates.append((label["size"], text))
    if material_candidates:
        material_candidates.sort(key=lambda item: item[0], reverse=True)
        title["material"] = material_candidates[0][1]
    # 名称：标题栏右侧区域内字号较大的中文短文本
    name_candidates = []
    fcx = (frame[0] + frame[2]) / 2.0 if frame else 0
    for label in labels:
        text = label["text"].strip()
        normalized = norm(text)
        if not (2 <= len(normalized) <= 30) or not re.search(r"[\u4e00-\u9fa5]", normalized):
            continue
        if any(word in normalized for word in COMPANY_WORDS):
            title["company"] = text
            continue
        if any(norm(anchor) in normalized for anchor in TITLE_ANCHORS):
            continue
        if normalized in {norm(header) for header in BOM_HEADERS}:
            continue
        if normalized.startswith("(") or normalized.startswith("（"):
            continue
        if WEIGHT_RE.match(normalized) or SCALE_RE.search(normalized):
            continue
        cx = rect_center(label["bbox"])[0]
        right_side = cx >= fcx + (frame[2] - frame[0]) * 0.12 if frame else True
        name_candidates.append((1 if right_side else 0, label["size"], -len(normalized), text))
    if name_candidates:
        name_candidates.sort(reverse=True)
        title["name"] = name_candidates[0][3]
    if not title["scaleText"]:
        warnings.append("标题栏未找到比例文字")
    if not title["drawingNumber"]:
        warnings.append("标题栏未找到图号")
    return title, warnings


def detect_bom_table(prims, frame):
    """
    识别 BOM 表：以「序号+代号+名称+数量」表头行为锚，向上延伸表格
    """
    labels = prims["labels"]
    horizontals = prims["_horizontals"]
    entries = []
    for label in labels:
        normalized = norm(label["text"])
        if not normalized or len(normalized) > 8:
            continue
        for header in BOM_HEADERS:
            if normalized == norm(header):
                entries.append({"header": header, "label": label})
                break
    if not entries:
        return []
    # 找表头行：滑窗内不同表头词最多
    entries.sort(key=lambda entry: rect_center(entry["label"]["bbox"])[1])
    best = None
    for index, entry in enumerate(entries):
        cy = rect_center(entry["label"]["bbox"])[1]
        members = [item for item in entries if abs(rect_center(item["label"]["bbox"])[1] - cy) <= 16]
        distinct = {item["header"] for item in members}
        score = len(distinct) + (2 if "序号" in distinct else 0) + (2 if "代号" in distinct else 0) + (1 if "名称" in distinct else 0)
        if best is None or score > best[0]:
            best = (score, members, distinct)
    if best is None:
        return []
    _score, members, distinct = best
    if not ({"序号", "代号"} <= distinct and len(distinct) >= 3):
        return []
    header_rect = union_rect([item["label"]["bbox"] for item in members])
    header_y = (header_rect[1] + header_rect[3]) / 2.0
    header_height = max(item["label"]["bbox"][3] - item["label"]["bbox"][1] for item in members)
    x0, x1 = header_rect[0], header_rect[2]
    # 表格横向范围：表头两侧 30pt 内最近的、覆盖表头高度的竖线
    cols = [line["pos"] for line in prims["_verticals"]
            if line["a0"] <= header_y and line["a1"] >= header_y]
    left_candidates = [value for value in cols if value <= x0 and x0 - value <= 30]
    right_candidates = [value for value in cols if value >= x1 and value - x1 <= 30]
    if left_candidates:
        x0 = min(left_candidates)
    if right_candidates:
        x1 = max(right_candidates)
    # 表格顶部：从表头向上，连续横线（覆盖表头宽度）
    rows = [line["pos"] for line in horizontals
            if line["a0"] <= x0 + 8 and line["a1"] >= x1 - 8]
    rows = sorted(set(round(value, 1) for value in rows))
    top = header_y
    previous = header_y
    for value in reversed([row for row in rows if row <= header_y + 2]):
        if abs(previous - value) <= header_height * 5.0:
            top = value
            previous = value
        else:
            break
    below = [row for row in rows if row >= header_y + header_height * 0.4]
    bottom = below[0] if below else header_y + header_height
    if frame and top < frame[1] + 2:
        top = frame[1] + 2
    rect = [x0, top, x1, bottom]
    if rect_area(rect) < 400:
        return []
    columns = []
    header_members = sorted(members, key=lambda item: item["label"]["bbox"][0])
    centers = [rect_center(item["label"]["bbox"])[0] for item in header_members]
    for index, item in enumerate(header_members):
        left = (centers[index - 1] + centers[index]) / 2.0 if index > 0 else x0
        right = (centers[index] + centers[index + 1]) / 2.0 if index + 1 < len(centers) else x1
        columns.append({"header": item["header"], "x0": left, "x1": right})
    return [{"rect": rect, "headerY": header_y, "headerHeight": header_height,
             "headers": header_members, "columns": columns, "rowLines": rows}]


def parse_bom(labels, table):
    rect = table["rect"]
    columns = table["columns"]
    header_texts = {norm(item["label"]["text"]) for item in table["headers"]}
    inside = [label for label in labels if rect_contains_point(rect, rect_center(label["bbox"]), pad=2.0)]
    if not inside:
        return []
    heights = sorted(label["size"] for label in inside)
    tolerance = max(2.5, heights[len(heights) // 2] * 0.5)
    inside.sort(key=lambda label: rect_center(label["bbox"])[1])
    clusters = []
    for label in inside:
        cy = rect_center(label["bbox"])[1]
        if clusters and cy - clusters[-1]["maxY"] <= tolerance:
            clusters[-1]["labels"].append(label)
            clusters[-1]["maxY"] = max(clusters[-1]["maxY"], cy)
        else:
            clusters.append({"labels": [label], "maxY": cy})
    bom = []
    for cluster in clusters:
        cells = {column["header"]: "" for column in columns}
        for label in cluster["labels"]:
            normalized = norm(label["text"])
            if normalized in header_texts:
                continue
            # 同一列多次出现时只保留首个，避免把位置文本拼进单元格
            for column in columns:
                if column["x0"] <= rect_center(label["bbox"])[0] <= column["x1"]:
                    if not cells[column["header"]]:
                        cells[column["header"]] = label["text"]
                    break
        index_match = re.search(r"\d{1,3}", cells.get("序号", ""))
        if not index_match:
            continue
        qty_match = re.search(r"\d+", cells.get("数量", ""))
        bom.append({
            "index": int(index_match.group(0)),
            "partNumber": cells.get("代号", "").strip(),
            "name": cells.get("名称", "").strip(),
            "qty": int(qty_match.group(0)) if qty_match else None,
            "material": cells.get("材料", "").strip(),
            "weight": (cells.get("单件", "").strip() or cells.get("重量", "").strip()),
            "note": cells.get("备注", "").strip(),
            "y": round(rect_center(cluster["labels"][0]["bbox"])[1], 1),
        })
    bom.sort(key=lambda item: item["index"], reverse=True)
    return bom


def detect_sheet(prims, drawing_hint=""):
    horizontals, verticals = linesValue(prims)
    prims["_horizontals"] = horizontals
    prims["_verticals"] = verticals
    frame_rects = detect_frame_rects(prims, horizontals, verticals)
    outer_frame = frame_rects[0] if frame_rects else None
    if outer_frame is None:
        outer_frame = [prims["widthPt"] * 0.04, prims["heightPt"] * 0.04,
                       prims["widthPt"] * 0.96, prims["heightPt"] * 0.96]
    title_rect, anchor_entries = detect_title_block(prims, outer_frame)
    title, title_warnings = parse_title_fields(prims, title_rect, outer_frame)
    tables = detect_bom_table(prims, outer_frame)
    bom = parse_bom(prims["labels"], tables[0]) if tables else []
    table_rect = tables[0]["rect"] if tables else None
    page_area = prims["widthPt"] * prims["heightPt"]
    frame_area = max(1.0, rect_area(outer_frame))
    table_page = False
    if table_rect is not None:
        all_text = norm(" ".join(label["text"] for label in prims["labels"]))
        has_table_title = any(word in all_text for word in TABLE_TITLE_WORDS)
        big_table = rect_area(table_rect) > frame_area * 0.30 and rect_area(table_rect) > page_area * 0.22
        table_page = bool(has_table_title and big_table)
    exclude_rects = []
    if title_rect is not None:
        exclude_rects.append(title_rect)
    if table_rect is not None and (table_rect[2] - table_rect[0]) > 60:
        exclude_rects.append(table_rect)
    return {
        "frameRects": frame_rects,
        "outerFrame": outer_frame,
        "titleBlockRect": title_rect,
        "title": title,
        "bom": bom,
        "tableRect": table_rect,
        "isTablePage": table_page,
        "excludeRects": exclude_rects,
        "warnings": title_warnings,
    }


def frame_lines_to_exclude(prims, sheet, tolerance=1.2):
    """
    返回与边框重合的线段 id 集合（视图切分时剔除）
    """
    rects = list(sheet.get("frameRects") or [])
    outer = sheet.get("outerFrame")
    if outer is not None:
        rects = [rect for rect in rects if rect_area(rect) >= rect_area(outer) * 0.5] + [outer]
    result = set()
    for index, segment in enumerate(prims["segments"]):
        for rect in rects:
            on_edge = (
                (min(abs(segment["y1"] - rect[1]), abs(segment["y2"] - rect[1])) <= tolerance and
                 min(segment["x1"], segment["x2"]) >= rect[0] - tolerance and
                 max(segment["x1"], segment["x2"]) <= rect[2] + tolerance) or
                (min(abs(segment["y1"] - rect[3]), abs(segment["y2"] - rect[3])) <= tolerance and
                 min(segment["x1"], segment["x2"]) >= rect[0] - tolerance and
                 max(segment["x1"], segment["x2"]) <= rect[2] + tolerance) or
                (min(abs(segment["x1"] - rect[0]), abs(segment["x2"] - rect[0])) <= tolerance and
                 min(segment["y1"], segment["y2"]) >= rect[1] - tolerance and
                 max(segment["y1"], segment["y2"]) <= rect[3] + tolerance) or
                (min(abs(segment["x1"] - rect[2]), abs(segment["x2"] - rect[2])) <= tolerance and
                 min(segment["y1"], segment["y2"]) >= rect[1] - tolerance and
                 max(segment["y1"], segment["y2"]) <= rect[3] + tolerance)
            )
            if on_edge:
                result.add(index)
                break
    return result


if __name__ == "__main__":
    import json
    import sys
    import fitz
    from pdfgeom import page_primitives

    if len(sys.argv) < 2:
        raise SystemExit("usage: sheetmeta.py <pdf> [page]")
    page_no = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    document = fitz.open(sys.argv[1])
    prims = page_primitives(document[page_no])
    sheet = detect_sheet(prims)
    summary = {
        "frameRects": [[round(v, 1) for v in rect] for rect in sheet["frameRects"]][:4],
        "outerFrame": [round(v, 1) for v in sheet["outerFrame"]],
        "titleBlockRect": [round(v, 1) for v in sheet["titleBlockRect"]] if sheet["titleBlockRect"] else None,
        "title": sheet["title"],
        "tableRect": [round(v, 1) for v in sheet["tableRect"]] if sheet["tableRect"] else None,
        "isTablePage": sheet["isTablePage"],
        "bomCount": len(sheet["bom"]),
        "bom": sheet["bom"][:5],
        "warnings": sheet["warnings"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
