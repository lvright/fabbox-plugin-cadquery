"""
Fabbox 图纸集审计（图纸集 → 3D 流水线的阶段 A）。

输入：一个 PDF 目录（CAXA/其它 CAD 导出的机械图纸集）。
输出：写入指定输出目录的 audit.json / audit.md / bom.json，以及 stdout 上一行
FABBOX_DRAWINGSET_RESULT JSON。

本阶段对图纸目录只读，提取：

* 每张图的标题栏数据（图号、名称、材料、重量、比例）
* 明细表页与组件页里的 BOM 行
* 图纸树 / 覆盖缺口 / 图号冲突
* 矢量可行性统计（轮廓线宽、近似视图聚类）

依赖：PDF 解析库（fitz）与 pdfplumber。不联网、不调用 LLM
"""
import json
import csv
import os
import re
import sys
import time
import traceback

MARKER = "FABBOX_DRAWINGSET_RESULT "

KNOWN_MATERIALS = ("4045", "3003", "4343", "6061", "6063", "G77", "A3", "丁腈橡胶", "铝型材")
NUMBER_RE = re.compile(r"(?<![0-9A-Z])([A-Z]{1,5}-[0-9A-Z]+(?:-[0-9A-Z]+)+)(?![0-9A-Z])")
MODEL_CODE_RE = re.compile(r"[A-Za-z]{1,4}\d{2,5}")
SCALE_RE = re.compile(r"(?<!\d)(\d+)\s*:\s*(\d+(?:\.\d+)?)|(?<!\d)(\d+(?:\.\d+)?)\s*:\s*(\d+)(?!\d)")
WEIGHT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:g|克)\b", re.IGNORECASE)


def norm_code(code):
    """
    归一化图号/零件代号，用于匹配（忽略标点，族内精确）
    """
    return re.sub(r"[^0-9A-Z]", "", str(code or "").upper())


def loose_code(code):
    """
    忽略产品代号可选的 B 后缀（如 R-8015B-... == R-8015-...）
    """
    raw = re.sub(r"(?<=\d)[Bb](?=[-_]|$)", "", str(code or ""))
    return norm_code(raw)


def segments(code):
    return re.findall(r"\d+", str(code or ""))


def filename_segments(name):
    return re.findall(r"(?<!\d)(\d{2})-(\d{2})(?!\d)", name)


def is_assembly_name(name):
    return any(key in name for key in ("总成", "组件"))


def is_parts_list(name, text):
    return any(key in name for key in ("明细表", "BOM", "零件清单", "物料清单")) or any(
        key in text for key in ("零件明细表", "物料清单", "BOM")
    )


def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def load_fitz():
    try:
        import fitz  # PDF 解析库
        return fitz
    except Exception:
        return None


def load_pdfplumber():
    try:
        import pdfplumber
        return pdfplumber
    except Exception:
        return None


LABEL_GROUPS = {
    "number": ("图样代号", "图号", "DWG NO", "DRAWING NO", "PART NO"),
    "name": ("名称", "TITLE"),
    "material": ("材料", "MATERIAL"),
    "scale": ("比例", "SCALE"),
    "weight": ("重量", "WEIGHT"),
}


def label_fields(page):
    """
    读取“标签/值”式标题栏（网格样式：'图样代号 / DWG NO' + 下方数值）
    """
    try:
        raw_blocks = page.get_text("blocks")
    except Exception:
        return {}
    blocks = []
    for block in raw_blocks:
        lines = [clean(line) for line in str(block[4]).splitlines() if clean(line)]
        if lines:
            blocks.append({"x0": block[0], "y0": block[1], "x1": block[2], "y1": block[3], "lines": lines})
    label_tokens = {key: tuple(token.lower() for token in tokens) for key, tokens in LABEL_GROUPS.items()}
    label_words = ("title", "dwg", "drawing", "material", "weight", "scale", "design", "check", "approve", "company", "sheet", "stage", "rev")

    def valid(key, value):
        text = clean(value)
        if not text or len(text) > 60:
            return False
        lower = text.lower()
        if any(word in lower for word in label_words):
            return False
        if key == "number":
            return bool(re.search(r"[A-Z]{1,6}[-_ ]?\d[\w.\-/]{2,}|\d{6,}", text.upper()))
        if key == "name":
            return bool(re.search(r"[\u4e00-\u9fff]{2,}", text))
        if key == "material":
            return bool(re.search(r"(4045|3003|4343|6061|6063|G77|AL|SUS|Q235|A3|丁腈|铝|钢)", text, re.IGNORECASE))
        if key == "scale":
            return bool(SCALE_RE.search(text))
        if key == "weight":
            return bool(re.search(r"\d", text))
        return False

    found = {}
    for block in blocks:
        for index, line in enumerate(block["lines"]):
            lower = line.lower()
            for key, tokens in label_tokens.items():
                if key in found:
                    continue
                token = next((item for item in tokens if item in lower), None)
                if token is None:
                    continue
                candidates = []
                position = lower.find(token)
                remainder = line[position + len(token):].strip(" :/|-·\t")
                candidates.append(remainder)
                candidates.extend(block["lines"][index + 1:index + 3])
                for other in blocks:
                    if other is block:
                        continue
                    vertical_gap = other["y0"] - block["y1"]
                    horizontal_overlap = min(block["x1"], other["x1"]) - max(block["x0"], other["x0"])
                    if -2 <= vertical_gap <= 55 and horizontal_overlap > 12:
                        candidates.extend(other["lines"][:3])
                for candidate in candidates:
                    if valid(key, candidate):
                        found[key] = clean(candidate)
                        break
    return found


def title_block(page):
    """
    挑选标题栏文本块：右下角，优先含图号的块
    """
    W, H = page.rect.width, page.rect.height
    blocks = []
    for block in page.get_text("blocks"):
        x0, y0, x1, y1, text = block[0], block[1], block[2], block[3], block[4]
        blocks.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "text": text.strip()})
    candidates = []
    for block in blocks:
        match = NUMBER_RE.search(block["text"])
        if not match:
            continue
        score = 0
        if block["x0"] >= W * 0.70:
            score += 2
        if block["y0"] >= H * 0.68:
            score += 2
        if block["x0"] >= W * 0.50:
            score += 1
        if block["y0"] >= H * 0.55:
            score += 1
        candidates.append((score, block["y0"], block, match.group(0)))
    labels = label_fields(page)
    if not candidates:
        if labels.get("number") or labels.get("name"):
            scale_text = labels.get("scale", "")
            scale_match = SCALE_RE.search(scale_text)
            paper_per_real = None
            if scale_match:
                left = scale_match.group(1) if scale_match.group(1) is not None else scale_match.group(3)
                right = scale_match.group(2) if scale_match.group(2) is not None else scale_match.group(4)
                try:
                    paper_per_real = float(left) / float(right)
                except (TypeError, ValueError, ZeroDivisionError):
                    paper_per_real = None
            weight = None
            weight_match = WEIGHT_RE.search(labels.get("weight", ""))
            if weight_match:
                try:
                    weight = float(weight_match.group(1))
                except ValueError:
                    weight = None
            return {
                "number": labels.get("number") or None,
                "name": labels.get("name") or "",
                "material": labels.get("material") or "",
                "weightG": weight,
                "scales": ([{"text": scale_text, "paperPerReal": paper_per_real}] if paper_per_real else []),
                "primaryScale": ({"text": scale_text, "paperPerReal": paper_per_real} if paper_per_real else None),
                "block": None,
            }
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best = candidates[0][2]
    number = candidates[0][3]
    num_cx = (best["x0"] + best["x1"]) / 2
    num_cy = (best["y0"] + best["y1"]) / 2

    def distance(block):
        return ((block["x0"] + block["x1"]) / 2 - num_cx) ** 2 + ((block["y0"] + block["y1"]) / 2 - num_cy) ** 2

    # 名称：标题栏带内、图号上方最近的短中文文本
    name = ""
    name_blocks = []
    for block in blocks:
        text = clean(block["text"])
        if not text or NUMBER_RE.search(text):
            continue
        if block["x0"] < W * 0.62 or block["y0"] >= best["y0"]:
            continue
        if best["y0"] - block["y0"] > 130:
            continue
        if MODEL_CODE_RE.fullmatch(text) or "有限公司" in text or "A/0" in text or "蒸发器" in text or text.startswith("("):
            continue
        if len(text) > 18 or not re.search(r"[\u4e00-\u9fff]", text):
            continue
        name_blocks.append(block)
    if name_blocks:
        name_blocks.sort(key=distance)
        name = clean(name_blocks[0]["text"])

    # 材料：整张图里第一个已知材料（零件图的材料写在标题区）
    material = ""
    materials = []
    for block in blocks:
        for candidate in KNOWN_MATERIALS:
            if candidate in block["text"]:
                materials.append(clean(block["text"]))
                break
    if materials:
        text = materials[0] if len(set(materials)) <= 3 else "多种材料"
        if text != "多种材料":
            match = re.search(r"(?:4045|3003|4343|6061|6063|G77|A3|丁腈橡胶|铝型材)[^\n]*", text)
            if match:
                text = match.group(0)
            text = re.split(r"A/0|\bA0\b", text)[0].strip()
        material = text

    # 重量与比例：选离图号最近的块
    weight = None
    weight_blocks = []
    for block in blocks:
        text = clean(block["text"])
        if WEIGHT_RE.search(text):
            weight_blocks.append(block)
    if weight_blocks:
        weight_blocks.sort(key=distance)
        match = WEIGHT_RE.search(weight_blocks[0]["text"])
        if match:
            try:
                weight = float(match.group(1))
            except ValueError:
                weight = None

    scales = []
    for block in blocks:
        text = clean(block["text"])
        for match in SCALE_RE.finditer(text):
            left = match.group(1) if match.group(1) is not None else match.group(3)
            right = match.group(2) if match.group(2) is not None else match.group(4)
            try:
                value = float(left) / float(right)
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            if 0.05 <= value <= 20:
                scales.append({"text": clean(match.group(0)), "paperPerReal": value, "block": block})
    scales.sort(key=lambda item: distance(item["block"]))
    primary_scale = {"text": scales[0]["text"], "paperPerReal": scales[0]["paperPerReal"]} if scales else None
    # 基于标签的标题栏字段可覆盖缺失的 CAXA 风格字段
    if not number:
        number = labels.get("number") or number
    if not name:
        name = labels.get("name") or name
    if not material:
        material = labels.get("material") or material
    if weight is None and labels.get("weight"):
        weight_match = WEIGHT_RE.search(labels["weight"])
        if weight_match:
            try:
                weight = float(weight_match.group(1))
            except ValueError:
                pass
    if primary_scale is None and labels.get("scale"):
        scale_match = SCALE_RE.search(labels["scale"])
        if scale_match:
            left = scale_match.group(1) if scale_match.group(1) is not None else scale_match.group(3)
            right = scale_match.group(2) if scale_match.group(2) is not None else scale_match.group(4)
            try:
                paper_per_real = float(left) / float(right)
            except (TypeError, ValueError, ZeroDivisionError):
                paper_per_real = None
            if paper_per_real and 0.05 <= paper_per_real <= 20:
                primary_scale = {"text": scale_match.group(0), "paperPerReal": paper_per_real}
                scales = [{"text": scale_match.group(0), "paperPerReal": paper_per_real}]
    return {
        "number": number,
        "name": name,
        "material": material,
        "weightG": weight,
        "scales": [{"text": item["text"], "paperPerReal": item["paperPerReal"]} for item in scales[:4]],
        "primaryScale": primary_scale,
        "block": [round(best["x0"]), round(best["y0"]), round(best["x1"]), round(best["y1"])],
    }


def vector_stats(page):
    drawings = page.get_drawings()
    widths = {}
    long_outline = []
    for drawing in drawings:
        width = round(float(drawing.get("width") or 0), 2)
        widths[width] = widths.get(width, 0) + 1
        for item in drawing["items"]:
            if item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            length = max(abs(p2.x - p1.x), abs(p2.y - p1.y))
            if length > 200 and width > 0:
                long_outline.append((round(length, 1), width))
    long_outline.sort(reverse=True)
    outline_width = None
    if widths:
        # 这些图纸里最粗的常用线宽就是零件轮廓
        plausible = [(width, count) for width, count in widths.items() if width >= 0.5]
        if plausible:
            plausible.sort(key=lambda item: (item[1], item[0]), reverse=True)
            outline_width = plausible[0][0]
    return {
        "paths": len(drawings),
        "widths": sorted(({"width": width, "count": count} for width, count in widths.items()), key=lambda item: item["count"], reverse=True)[:6],
        "outlineWidth": outline_width,
        "longSegments": long_outline[:5],
    }


def view_clusters(page, outline_width):
    """
    用轮廓路径包围盒的并查集近似划分视图
    """
    if not outline_width:
        return 0
    boxes = []
    for drawing in page.get_drawings():
        if round(float(drawing.get("width") or 0), 2) != outline_width:
            continue
        rect = drawing.get("rect")
        if rect and rect.width > 8 and rect.height > 8:
            boxes.append((rect.x0, rect.y0, rect.x1, rect.y1))
    parent = list(range(len(boxes)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(boxes)):
        ax0, ay0, ax1, ay1 = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx0, by0, bx1, by1 = boxes[j]
            if ax0 <= bx1 and bx0 <= ax1 and ay0 <= by1 and by0 <= ay1:
                union(i, j)
    clusters = {}
    for i in range(len(boxes)):
        clusters.setdefault(find(i), []).append(boxes[i])
    return len([group for group in clusters.values() if len(group) >= 2])


def compact_cells(row):
    return [clean(cell).replace("\n", "") for cell in row if clean(cell)]


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def split_slash_row(cells):
    """
    CAXA 会把两条 BOM 条目合并成一行 pdfplumber 行；按 '/' 拆开
    """
    if not any("/" in cell for cell in cells):
        return [cells]
    parts = [cell.split("/") for cell in cells]
    longest = max(len(part) for part in parts)
    if longest < 2:
        return [cells]
    rows = []
    for index in range(longest):
        rows.append([part[index].strip() if index < len(part) else "" for part in parts])
    return rows


def parse_bom_cell_row(cells, source):
    if len(cells) < 3:
        return None
    if not re.fullmatch(r"\d+", cells[0] or ""):
        return None
    seq = to_int(cells[0])
    if len(cells) >= 2 and NUMBER_RE.fullmatch(cells[1] or ""):
        code = cells[1]
        name = cells[2] if len(cells) > 2 else ""
        qty = to_int(cells[3]) if len(cells) > 3 else None
        material = cells[4] if len(cells) > 4 else ""
        note = cells[7] if len(cells) > 7 else (cells[-1] if cells[-1] and ("借用" in cells[-1] or "外购" in cells[-1]) else "")
        return {"seq": seq, "code": code, "name": name, "qty": qty, "material": material, "note": note, "source": source}
    # 外购行：没有图号，以“外购”结尾
    if any("外购" in cell for cell in cells):
        name = cells[1] if len(cells) > 1 else ""
        qty = to_int(cells[2]) if len(cells) > 2 else None
        material = cells[3] if len(cells) > 3 else ""
        return {"seq": seq, "code": "", "name": name, "qty": qty, "material": material, "note": "外购", "source": source}
    return None


def parse_merged_bom_row(cells, source):
    """
    一行里合并了两条 BOM 条目：['7 R-801/6 R-800','5-01-06/9-01-07', ...]
    """
    if len(cells) < 4 or "/" not in cells[0] or "/" not in cells[1]:
        return []
    first_parts = cells[0].split("/")
    second_parts = cells[1].split("/")
    if len(first_parts) != 2 or len(second_parts) != 2:
        return []
    rows = []
    for index in range(2):
        head = first_parts[index].strip()
        tail = second_parts[index].strip()
        seq_match = re.match(r"^(\d+)\s+(.*)$", head)
        if not seq_match:
            continue
        seq_value = int(seq_match.group(1))
        code = (seq_match.group(2).strip() + tail).strip()
        if not NUMBER_RE.fullmatch(code):
            continue
        name = ""
        if len(cells) > 2:
            name = cells[2].split("/")[index].strip() if "/" in cells[2] else (cells[2] if index == 0 else "")
        qty = None
        if len(cells) > 3:
            qty_value = cells[3].split("/")[index].strip() if "/" in cells[3] else (cells[3] if index == 0 else "")
            qty = to_int(qty_value)
        material = ""
        if len(cells) > 4:
            material = cells[4].split("/")[index].strip() if "/" in cells[4] else (cells[4] if index == 0 else "")
        note = ""
        if len(cells) > 7:
            note = cells[7].split("/")[index].strip() if "/" in cells[7] else (cells[7] if index == 0 else "")
        rows.append({"seq": seq_value, "code": code, "name": name, "qty": qty, "material": material, "note": note, "source": source})
    return rows


def parse_merged_cells(cells, source):
    """
    解析每行两条目的 CAXA BOM 行中的一条（已按换行拆开）
    """
    if len(cells) < 4:
        return None
    first = re.match(r"^(\d+)\s+(.*)$", cells[0] or "")
    if not first:
        return None
    seq = int(first.group(1))
    code = first.group(2).strip() + (cells[1].strip() if len(cells) > 1 else "")
    if not NUMBER_RE.fullmatch(code):
        return None
    name = cells[2] if len(cells) > 2 else ""
    qty = to_int(cells[3]) if len(cells) > 3 else None
    material = cells[4] if len(cells) > 4 else ""
    note = ""
    for value in cells[7:]:
        if re.search(r"借用|外购|^L=|L=", value or ""):
            note = value
            break
    return {"seq": seq, "code": code, "name": name, "qty": qty, "material": material, "note": note, "source": source}


def parse_bom_table(table, source):
    rows = []
    for row in table:
        raw = [str(cell if cell is not None else "").strip() for cell in row]
        raw = [cell for cell in raw if cell]
        if not raw:
            continue
        if max(len(cell) for cell in raw) > 300:
            continue
        first_parts = raw[0].split("\n")
        second_parts = raw[1].split("\n") if len(raw) > 1 else [""]
        merged = (
            len(first_parts) > 1
            and len(second_parts) > 1
            and all(re.match(r"^\d+\s+R-", part.strip()) for part in first_parts if part.strip())
        )
        if merged:
            all_parts = [cell.split("\n") for cell in raw]
            longest = max(len(parts) for parts in all_parts)
            for index in range(longest):
                sub = [parts[index].strip() if index < len(parts) else "" for parts in all_parts]
                sub = [value for value in sub if value]
                parsed = parse_merged_cells(sub, source)
                if parsed:
                    rows.append(parsed)
            continue
        cells = [clean(cell).replace("\n", " ") for cell in raw]
        parsed = parse_bom_cell_row(cells, source)
        if parsed:
            rows.append(parsed)
    return rows


def extract_bom(pdfplumber, path, source):
    rows = []
    if pdfplumber is None:
        return rows
    try:
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                for table in page.extract_tables():
                    if not table or len(table) < 3:
                        continue
                    rows.extend(parse_bom_table(table, source))
    except Exception:
        return []
    seen = set()
    unique = []
    for row in rows:
        key = (row["code"], row["qty"], row["name"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def parse_bom_from_text(text, source):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    rows = []
    for index, line in enumerate(lines):
        match = NUMBER_RE.fullmatch(line)
        if not match:
            continue
        tail = lines[index + 1:index + 4]
        name = next((item for item in tail if re.search(r"[\u4e00-\u9fff]", item) and len(item) <= 20), "")
        qty = next((int(item) for item in tail if re.fullmatch(r"\d+", item)), None)
        if name and qty is not None:
            rows.append({"seq": None, "code": match.group(0), "name": name, "qty": qty, "material": "", "note": "", "source": source})
    return rows


def audit(folder):
    fitz = load_fitz()
    if fitz is None:
        raise RuntimeError("缺少 PyMuPDF（fitz）。请在该 Python 环境安装：python3 -m pip install pymupdf pdfplumber")
    pdfplumber = load_pdfplumber()

    files = sorted(name for name in os.listdir(folder) if name.lower().endswith(".pdf"))
    if not files:
        raise RuntimeError("目录里没有 PDF：" + folder)

    sheets = []
    for name in files:
        path = os.path.join(folder, name)
        try:
            doc = fitz.open(path)
            page = doc[0]
            text = page.get_text()
            title = title_block(page)
            stats = vector_stats(page)
            clusters = view_clusters(page, stats.get("outlineWidth"))
            sheets.append({
                "file": name,
                "sizeKB": round(os.path.getsize(path) / 1024),
                "pages": doc.page_count,
                "textChars": len(text),
                "titleNumber": title["number"] if title else None,
                "name": (title["name"] if title and title.get("name") else os.path.splitext(name)[0]),
                "nameSource": ("title" if title and title.get("name") else "filename"),
                "material": title["material"] if title else "",
                "weightG": title["weightG"] if title else None,
                "scales": title["scales"] if title else [],
                "primaryScale": title["primaryScale"]["text"] if title and title["primaryScale"] else None,
                "titleBlock": title["block"] if title else None,
                "paths": stats["paths"],
                "widths": stats["widths"],
                "outlineWidth": stats["outlineWidth"],
                "longSegments": stats["longSegments"],
                "viewsApprox": clusters,
                "isPartsList": is_parts_list(name, text),
                "textSample": clean(text)[:160],
            })
            doc.close()
        except Exception as exc:
            sheets.append({"file": name, "error": str(exc)[:300]})

    # 明细表页
    parts_list = next((sheet for sheet in sheets if sheet.get("isPartsList")), None)
    bom_sources = []
    if parts_list:
        path = os.path.join(folder, parts_list["file"])
        rows = extract_bom(pdfplumber, path, parts_list["file"])
        if not rows:
            with fitz.open(path) as doc:
                rows = parse_bom_from_text(doc[0].get_text(), parts_list["file"])
        if rows:
            bom_sources.append({"file": parts_list["file"], "level": "top", "rows": rows})

    # 外部 BOM CSV（生成/导出的图纸集常见）：当前目录或父目录
    if not bom_sources:
        csv_dirs = [folder, os.path.dirname(os.path.abspath(folder))]
        for csv_dir in csv_dirs:
            if not csv_dir or not os.path.isdir(csv_dir):
                continue
            for csv_name in sorted(os.listdir(csv_dir)):
                if not csv_name.lower().endswith(".csv"):
                    continue
                try:
                    with open(os.path.join(csv_dir, csv_name), "r", encoding="utf-8-sig", newline="") as handle:
                        reader = csv.DictReader(handle)
                        csv_rows = []
                        for record in reader:
                            keys = {str(key or "").strip(): str(value or "").strip() for key, value in record.items()}
                            code = next((value for key, value in keys.items() if key in ("件号", "代号", "图号", "code", "part_no", "partNo")), "")
                            part_name = next((value for key, value in keys.items() if key in ("名称", "零件名称", "name", "part_name")), "")
                            qty_raw = next((value for key, value in keys.items() if key in ("数量", "qty", "quantity")), "")
                            material = next((value for key, value in keys.items() if key in ("材料", "material")), "")
                            note = next((value for key, value in keys.items() if key in ("备注", "note")), "")
                            try:
                                qty = int(float(qty_raw)) if qty_raw else None
                            except ValueError:
                                qty = None
                            if part_name or code:
                                csv_rows.append({"seq": None, "code": code, "name": part_name, "qty": qty, "material": material, "note": note, "source": csv_name})
                        if csv_rows:
                            bom_sources.append({"file": csv_name, "level": "top", "rows": csv_rows})
                            break
                except Exception:
                    continue
            if bom_sources:
                break

    for sheet in sheets:
        if sheet.get("isPartsList") or not sheet.get("name"):
            continue
        if not is_assembly_name(sheet["name"]):
            continue
        path = os.path.join(folder, sheet["file"])
        rows = extract_bom(pdfplumber, path, sheet["file"])
        if rows:
            bom_sources.append({
                "file": sheet["file"],
                "level": "component",
                "code": sheet.get("titleNumber"),
                "name": sheet.get("name"),
                "rows": rows,
            })

    top = next((source for source in bom_sources if source["level"] == "top"), None)
    primary_rows = top["rows"] if top else (bom_sources[0]["rows"] if bom_sources else [])
    mechanical = [row for row in primary_rows if row.get("qty") is not None and "外购" not in (row.get("note") or "")]
    purchased = [row for row in primary_rows if row.get("qty") is not None and "外购" in (row.get("note") or "")]

    # 覆盖 / 冲突
    drawings = {}
    for sheet in sheets:
        number = sheet.get("titleNumber")
        if number:
            drawings.setdefault(norm_code(number), []).append(sheet)

    coverage = []
    for row in mechanical:
        key = norm_code(row.get("code"))
        hits = drawings.get(key, [])
        match = "exact"
        if not hits:
            loose = loose_code(row.get("code"))
            loose_hits = []
            for drawing_key, sheet_list in drawings.items():
                if loose_code(drawing_key) == loose:
                    loose_hits.extend(sheet_list)
            if len({sheet["file"] for sheet in loose_hits}) == 1:
                hits = loose_hits
                match = "loose"
        if not hits and row.get("name"):
            strong = [sheet for sheet in sheets if sheet.get("name") and (
                sheet["name"] == row["name"]
                or sheet["name"].startswith(row["name"] + " ")
                or sheet["name"].startswith(row["name"] + "（")
                or sheet["name"].startswith(row["name"] + "(")
            )]
            if len(strong) == 1:
                hits = strong
                match = "by-name"
                strong = []
            best_score = 0
            best_hits = []
            for sheet in (strong if strong else sheets):
                sheet_name = sheet.get("name") or ""
                if not sheet_name:
                    continue
                # 中文字符的最长公共前缀；可处理“活塞”与“活塞销”
                limit = min(len(row["name"]), len(sheet_name))
                length = 0
                while length < limit and row["name"][length] == sheet_name[length]:
                    length += 1
                if length >= 2 and length >= best_score:
                    if length > best_score:
                        best_score = length
                        best_hits = [sheet]
                    else:
                        best_hits.append(sheet)
            if len(best_hits) == 1:
                hits = best_hits
                match = "by-name"
        coverage.append({
            "seq": row.get("seq"),
            "code": row.get("code"),
            "name": row.get("name"),
            "qty": row.get("qty"),
            "kind": "assembly" if is_assembly_name(row.get("name") or "") else "part",
            "match": match if hits else None,
            "drawings": [hit["file"] for hit in hits],
            "covered": bool(hits),
        })

    missing = [item for item in coverage if not item["covered"] and item["kind"] == "part"]
    missing.sort(key=lambda item: item.get("seq") or 0)

    mechanical_codes = {norm_code(row.get("code")) for row in mechanical if row.get("code")}
    unmatched = []
    for sheet in sheets:
        number = sheet.get("titleNumber")
        if not number or sheet.get("isPartsList"):
            continue
        # 只标记明显不属于机械 BOM 的图纸
        if norm_code(number) not in mechanical_codes:
            unmatched.append(sheet["file"])
    # 同一图号出现在另一文件里，可能只是总成图的重复副本；
    # 未匹配列表仅作提示。

    def sheet_suffix(number):
        digits = re.findall(r"\d+", str(number or ""))
        if len(digits) >= 2:
            digits = digits[1:]  # 去掉产品族编号（8015 / 8009 / 6019 ...）
        return "-".join(digits)

    conflicts = []
    for sheet in sheets:
        number = sheet.get("titleNumber")
        if not number:
            continue
        file_segments = filename_segments(sheet["file"])
        if not file_segments:
            continue
        a, b = file_segments[0]
        suffix = sheet_suffix(number)
        if suffix == "00" and (a, b) == ("00", "00"):
            continue
        if suffix != a + "-" + b:
            conflicts.append({
                "type": "filename-vs-title",
                "file": sheet["file"],
                "titleNumber": number,
                "detail": "文件名前缀 " + a + "-" + b + " 与标题栏图号后缀 " + (suffix or "-") + " 不一致（可能是借用件/旧图号）",
            })
    by_number = {}
    for sheet in sheets:
        number = sheet.get("titleNumber")
        if number:
            by_number.setdefault(norm_code(number), []).append(sheet["file"])
    for key, names in by_number.items():
        if len(names) > 1:
            conflicts.append({"type": "duplicate-title", "code": key, "files": names, "detail": "多个文件使用同一图号"})
    for sheet in sheets:
        if not sheet.get("titleNumber") and not sheet.get("isPartsList"):
            conflicts.append({"type": "missing-title-number", "file": sheet["file"], "detail": "标题栏未解析到图号（可能是借用/示意/工艺用图）"})

    # 树：总成图 -> 顶层物料 -> 组件 BOM
    items = []
    for row in mechanical:
        node = {
            "code": row.get("code"),
            "name": row.get("name"),
            "qty": row.get("qty"),
            "kind": "assembly" if is_assembly_name(row.get("name") or "") else "part",
            "children": [],
        }
        if node["kind"] == "assembly":
            component = next((source for source in bom_sources if source["level"] == "component" and norm_code(source.get("code")) == norm_code(row.get("code"))), None)
            if component:
                node["children"] = [
                    {"code": child.get("code"), "name": child.get("name"), "qty": child.get("qty"), "note": child.get("note")}
                    for child in component["rows"]
                    if child.get("qty") is not None
                ]
                node["drawing"] = component["file"]
        items.append(node)
    root = next((item for item in items if item["kind"] == "assembly" and "总成" in (item["name"] or "")), None)
    if root is None:
        root = {"code": None, "name": "总成", "kind": "assembly", "qty": 1, "children": []}
    root["children"] = [item for item in items if item is not root]
    tree = root

    def sheet_kind(sheet):
        name = sheet.get("name") or ""
        if sheet.get("isPartsList"):
            return "parts-list"
        if "总成" in name:
            return "assembly"
        if "组件" in name:
            return "subassembly"
        if "检漏" in sheet.get("file", ""):
            return "process"
        if not sheet.get("titleNumber"):
            return "reference"
        return "part"

    for sheet in sheets:
        sheet["kind"] = sheet_kind(sheet)
        if sheet["kind"] in ("assembly", "subassembly"):
            sheet["material"] = "多种材料"
        if sheet["kind"] == "parts-list":
            sheet["material"] = ""

    result = {
        "folder": os.path.abspath(folder),
        "generatedAt": int(time.time() * 1000),
        "python": sys.version.split()[0],
        "summary": {
            "pdfFiles": len(files),
            "mechanicalItems": len(mechanical),
            "purchasedItems": len(purchased),
            "partsWithDrawings": sum(1 for item in coverage if item["covered"] and item["kind"] == "part"),
            "partsMissingDrawings": len(missing),
            "conflicts": len(conflicts),
            "bomSources": len(bom_sources),
            "bomStatus": ("present" if bom_sources else "missing"),
            "coverageStatus": ("checked" if bom_sources else "unknown"),
        },
        "sheets": sheets,
        "bom": {
            "primarySource": top["file"] if top else None,
            "mechanical": mechanical,
            "purchased": purchased,
            "sources": [{"file": source["file"], "level": source["level"], "rows": len(source["rows"])} for source in bom_sources],
        },
        "tree": tree,
        "coverage": coverage,
        "missingDrawings": missing,
        "unmatchedDrawings": unmatched,
        "conflicts": conflicts,
        "notes": [
            "阶段 A 只做图纸集审计，不建 3D；数字来自 PDF 标题栏/明细表/矢量统计，供后续逐件建模与装配使用。",
            "带 '借用/外购' 的项按备注识别；覆盖判定按代号规范化（R-8015B == R-8015）匹配。",
            "viewsApprox 是轮廓路径聚类的近似视图数，不是精确视图分割。",
        ],
    }
    return result


def render_markdown(result):
    lines = []
    lines.append("# 图纸集审计报告（阶段 A）")
    lines.append("")
    lines.append("- 目录：`" + result["folder"] + "`")
    lines.append("- PDF 数量：" + str(result["summary"]["pdfFiles"]))
    lines.append("- 机械件：%d（零件图覆盖 %d，缺图 %d）｜外购件：%d" % (
        result["summary"]["mechanicalItems"],
        result["summary"]["partsWithDrawings"],
        result["summary"]["partsMissingDrawings"],
        result["summary"]["purchasedItems"],
    ))
    lines.append("- BOM 来源：" + str(result["summary"]["bomSources"]) + " 张（主表：" + str(result["bom"]["primarySource"]) + "）")
    lines.append("")
    lines.append("## 图纸清单")
    lines.append("")
    lines.append("| 文件 | 图号 | 名称 | 材料 | 比例 | 视图(approx) | 轮廓线宽 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for sheet in result["sheets"]:
        if sheet.get("error"):
            lines.append("| " + sheet["file"] + " | - | - | - | - | - | 读取失败：" + sheet["error"][:60] + " |")
            continue
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            sheet["file"], sheet.get("titleNumber") or "-", sheet.get("name") or "-",
            sheet.get("material") or "-", sheet.get("primaryScale") or "-",
            sheet.get("viewsApprox"), sheet.get("outlineWidth"),
        ))
    lines.append("")
    lines.append("## 图纸树（BOM 来源）")
    lines.append("")
    def walk(node, depth=0):
        label = ("  " * depth) + "- " + (node.get("name") or "") + (("（" + node["code"] + "）") if node.get("code") else "")
        if node.get("qty") not in (None, 1):
            label += " ×" + str(node["qty"])
        lines.append(label)
        for child in node.get("children") or []:
            walk(child, depth + 1)
    walk(result["tree"])
    lines.append("")
    lines.append("## 缺失零件图")
    lines.append("")
    if result["missingDrawings"]:
        for item in result["missingDrawings"]:
            lines.append("- **" + item["name"] + "**（" + item["code"] + "，数量 " + str(item["qty"]) + "）")
    else:
        lines.append("- 未发现缺失的机械零件图。")
    lines.append("")
    lines.append("## 编号/图纸集冲突")
    lines.append("")
    if result["conflicts"]:
        for item in result["conflicts"]:
            detail = item.get("detail") or ""
            target = item.get("file") or item.get("code") or ""
            lines.append("- [" + item["type"] + "] " + str(target) + "：" + detail)
    else:
        lines.append("- 未发现明显冲突。")
    lines.append("")
    lines.append("## 未匹配到 BOM 的图纸")
    lines.append("")
    lines.append("、".join(result["unmatchedDrawings"]) if result["unmatchedDrawings"] else "无")
    lines.append("")
    lines.append("## 下一步")
    lines.append("")
    lines.append("1. 先确认缺失图/借用图（口琴管、散热带等标准件可用参数化模板替代）。")
    lines.append("2. 按零件族逐件建模：集流管/边板/管堵/接头/进出管/侧板/隔离片/垫片。")
    lines.append("3. 用本报告中的比例、材料、重量做每件自检（包围盒/孔数/体积 vs 重量）。")
    lines.append("4. 装配后重投影 2D 与源图对比，按差异迭代。")
    return "\n".join(lines)


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: drawing_set.py <json-config>")
    config = json.loads(sys.argv[1])
    folder = config.get("path")
    output_dir = config.get("outputDir")
    if not folder or not os.path.isdir(folder):
        raise SystemExit("图纸目录不存在：" + str(folder))
    result = audit(folder)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
        with open(os.path.join(output_dir, "audit.json"), "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
        with open(os.path.join(output_dir, "bom.json"), "w", encoding="utf-8") as handle:
            json.dump(result["bom"], handle, ensure_ascii=False, indent=2)
        with open(os.path.join(output_dir, "audit.md"), "w", encoding="utf-8") as handle:
            handle.write(render_markdown(result))
    print(MARKER + json.dumps({
        "ok": True,
        "folder": result["folder"],
        "outputDir": output_dir,
        "summary": result["summary"],
        "missingDrawings": [item["name"] for item in result["missingDrawings"]],
        "conflicts": len(result["conflicts"]),
        "sheets": len(result["sheets"]),
    }, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=2)}, ensure_ascii=False))
        sys.exit(1)
