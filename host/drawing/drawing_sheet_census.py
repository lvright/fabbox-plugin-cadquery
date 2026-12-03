"""
图纸张次 / 缺页审计（drawing sheet census）。

从图纸集内每张 PDF 的标题栏解析「共 N 张 第 M 张（页）」，按图号（标题栏图号）分组，
输出每个图号的张次覆盖（presentPages / missingPages / coverage），以及整包 summary
（哪些图号缺页、缺页总数、无法判定项）。

不绑定产品：只依赖标题栏文本与 PDF 矢量/文本，不读取任何硬编码尺寸。

解析要点（不同 CAD 导出方式都要能覆盖）：
- 「共 / 第 / 张 / 页」与数字常常是**独立的 span、甚至独立的 line/block**，
但仍在同一视觉行（y 中心差 <~2pt）。因此按 y 中心把页面上的 span 聚成"行"，
再按 x 排序后做 共→(数字)→张/页 与 第→(数字)→张/页 的匹配。
- 兼容整段文本写在同一个 span 里的情况（如 "共7张 第2张"），对整行文本做正则。
- 数字 span 缺失（例如只印了「共 张 第 张」）→ 该项标 unknown，不猜测。

输出：
<outputDir>/sheet-census.json
<outputDir>/sheet-census.md
stdout 末行：`FABBOX_SHEETCENSUS_RESULT {json}`

CLI:
python3 drawing_sheet_census.py '<json>'
json = {"path":"<图纸目录>", "outputDir":"<目录>", "auditJson":"<可选 audit.json>"}
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from typing import Any, Dict, List, Optional, Sequence, Tuple

MARKER = "FABBOX_SHEETCENSUS_RESULT"
SCHEMA = "fabbox-drawing-sheet-census/v1"

CODE_RE = re.compile(r"\b[A-Z]{1,5}-[A-Z0-9]{1,10}(?:-[A-Z0-9]{1,10})*\b")
# 一行内的数字 token（标题栏里 N/M 一般是 1-3 位，容忍带空格/全角）
NUM_RE = re.compile(r"^\d{1,3}$")
# 整行文本回退：共 N 张/页、第 M 张/页
TOTAL_RE = re.compile(r"共\s*(\d{1,3})\s*[张頁页]")
PAGE_RE = re.compile(r"第\s*(\d{1,3})\s*[张頁页]")
# 标题栏里偶尔写成「共 7 张 第 2 张」以外，还有「共 7 页 第 2 页」
END_TOKENS = ("张", "頁", "页")
ROW_TOL_PT = 5.0          # 同一视觉行的 y 中心容差（pt）
TITLE_ZONE_X = 0.45       # 标题栏/明细区域：页面右侧
TITLE_CODE_FONT_MIN = 9.0 # 图号 block 的字号一般比其它小字大


def load_fitz():
    try:
        import fitz  # type: ignore
        return fitz
    except Exception:
        return None


# 标题栏「共 N 张 第 M 张」解析
def spansValue(page) -> List[Dict[str, Any]]:
    """
    页面全部 span：[{x0,y0,x1,y1,text,yc,size}]
    """
    out: List[Dict[str, Any]] = []
    try:
        data = page.get_text("dict")
    except Exception:
        return out
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = str(span.get("text", "")).strip()
                if not text:
                    continue
                x0, y0, x1, y1 = [float(v) for v in span.get("bbox", (0, 0, 0, 0))]
                out.append({
                    "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                    "text": text,
                    "yc": (y0 + y1) / 2.0,
                    "size": float(span.get("size") or 0.0),
                })
    return out


def rowsValue(spans: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """
    按 y 中心把 span 聚成视觉行（CAD 导出常把数字与汉字拆到不同 line/block）
    """
    rows: List[Dict[str, Any]] = []
    for span in sorted(spans, key=lambda s: s["yc"]):
        placed = False
        for row in rows:
            if abs(span["yc"] - row["yc"]) <= ROW_TOL_PT:
                row["spans"].append(span)
                row["yc"] = sum(s["yc"] for s in row["spans"]) / len(row["spans"])
                placed = True
                break
        if not placed:
            rows.append({"yc": span["yc"], "spans": [span]})
    rows.sort(key=lambda r: r["yc"])
    for row in rows:
        row["spans"].sort(key=lambda s: s["x0"])
    return [row["spans"] for row in rows]


def tokens(row: Sequence[Dict[str, Any]]) -> List[Tuple[float, str, Dict[str, Any]]]:
    return [(s["x0"], s["text"], s) for s in row]


def find_title_row(rows: Sequence[Sequence[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """
    找含 共 / 第 的视觉行，并解析 N/M。

    返回 {"totalSheets","page","rowY","spans","totalRaw","pageRaw","present":bool}
    present 为 False 表示该行存在但数字缺失/无法判定
    """
    for row in rows:
        texts = [s["text"] for s in row]
        joined = " ".join(texts)
        has_total = any(t == "共" for t in texts) or ("共" in joined)
        has_page = any(t == "第" for t in texts) or ("第" in joined)
        if not (has_total or has_page):
            continue
        row_y = sum(s["yc"] for s in row) / len(row)
        # 整行文本正则（兼容整段 span / 数字与汉字合并）
        total = None
        page_no = None
        m = TOTAL_RE.search(joined)
        if m:
            total = int(m.group(1))
        m2 = PAGE_RE.search(joined)
        if m2:
            page_no = int(m2.group(1))
        # 位置法：共 → 数字 → 张/页；第 → 数字 → 张/页（数字是独立 span）
        if total is None or page_no is None:
            toks = tokens(row)
            for idx, (x, text, _s) in enumerate(toks):
                if text != "共" or total is not None:
                    continue
                num, end = scan_after(toks, idx)
                if num is not None and end is not None:
                    total = num
            for idx, (x, text, _s) in enumerate(toks):
                if text != "第" or page_no is not None:
                    continue
                num, end = scan_after(toks, idx)
                if num is not None and end is not None:
                    page_no = num
        if total is None and page_no is None:
            # 只有「共 张 第 张」也会命中（数字缺失）→ 记录为不可判定
            if any(t in END_TOKENS for t in texts):
                return {"totalSheets": None, "page": None, "rowY": row_y,
                        "spans": list(row), "present": False,
                        "reason": "标题栏「共/第」后无数字 span"}
            continue
        return {"totalSheets": total, "page": page_no, "rowY": row_y,
                "spans": list(row), "present": True,
                "reason": None if (total is not None and page_no is not None) else "N 或 M 之一缺失"}
    return None


def scan_after(toks: Sequence[Tuple[float, str, Dict[str, Any]]], idx: int):
    """
    从 toks[idx] 往右找第一个数字，再往后找 张/页 结束符。返回 (num, end_text)
    """
    num = None
    end = None
    for j in range(idx + 1, len(toks)):
        text = toks[j][1]
        if num is None:
            if NUM_RE.match(text):
                num = int(text)
            elif text in END_TOKENS:
                # 先遇到结束符 → 数字缺失
                return None, text
            continue
        if text in END_TOKENS:
            end = text
            break
        if NUM_RE.match(text):
            # 两个数字连续出现：取更靠近结束符的第二个（常见于「共 7 1 张」这类噪声）
            num = int(text)
    return num, end


def title_numberValue(page, title_row: Optional[Dict[str, Any]], spans: Sequence[Dict[str, Any]]
                  ) -> Tuple[Optional[str], Optional[str]]:
    """
    从标题栏区域解析图号。返回 (titleNumber, source)。

    标题栏区域 = 含「共/第」行的视觉行附近、页面右侧的 block。
    选字号最大、离该行最近的 code-like token
    """
    W = float(page.rect.width)
    if title_row is not None:
        y_lo = title_row["rowY"] - 40.0
        y_hi = title_row["rowY"] + 8.0
        x_lo = W * TITLE_ZONE_X
    else:
        H = float(page.rect.height)
        y_lo, y_hi = H * 0.5, H * 0.95
        x_lo = W * TITLE_ZONE_X
    candidates = []
    for span in spans:
        if span["x0"] < x_lo or not (y_lo <= span["y0"] <= y_hi or y_lo <= span["y1"] <= y_hi):
            continue
        codes = CODE_RE.findall(span["text"])
        for code in codes:
            candidates.append((code, span))
    if not candidates:
        return None, "none"
    # 排除明显是 BOM 代号行（大量 code 挤在一起）的情况：优先字号大者
    def rank(item):
        code, span = item
        # 图号 block 字号通常 >= 明细表行字号；再按离标题栏行距离排序
        if title_row is not None:
            dist = abs(span["yc"] - title_row["rowY"])
        else:
            dist = 0.0
        return (-round(span["size"], 1), dist)
    candidates.sort(key=rank)
    best_code, best_span = candidates[0]
    # 若最佳候选字号很小（明细表行），尝试在标题栏行附近再找大字号的
    for code, span in candidates:
        if span["size"] >= TITLE_CODE_FONT_MIN and abs(span["y0"] - (title_row or {}).get("rowY", span["y0"])) <= 30:
            best_code, best_span = code, span
            break
    return best_code, "title-block"


def parse_sheet(page) -> Dict[str, Any]:
    """
    解析单页标题栏：共N张 第M张 + 图号
    """
    spans = spansValue(page)
    rows = rowsValue(spans)
    title_row = find_title_row(rows)
    title_number, source = title_numberValue(page, title_row, spans)
    return {
        "totalSheets": title_row["totalSheets"] if title_row else None,
        "page": title_row["page"] if title_row else None,
        "titleRowY": round(title_row["rowY"], 2) if title_row else None,
        "titleNumber": title_number,
        "titleNumberSource": source,
        "hasTitleBlock": title_row is not None,
        "parseReason": (title_row or {}).get("reason"),
    }


# 分组 / 统计
def norm_code(code: Optional[str]) -> Optional[str]:
    if not code:
        return None
    text = str(code).strip().upper()
    text = re.sub(r"\s+", "", text)
    # 统一分隔符：R_8015B_00 -> R-8015B-00
    text = text.replace("_", "-")
    return text or None


def product_code(title_number: Optional[str]) -> Optional[str]:
    """
    产品代号前缀：R-8015B-00 -> R-8015B；R-8006-01-01 -> R-8006；R-LX-8009-02 -> R-LX
    """
    code = norm_code(title_number)
    if not code:
        return None
    parts = [p for p in code.split("-") if p]
    if len(parts) >= 2 and parts[0].isalpha():
        return parts[0] + "-" + parts[1]
    return "-".join(parts[:2]) or code


def audit_index(audit: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    by_file: Dict[str, Dict[str, Any]] = {}
    if not isinstance(audit, dict):
        return by_file, {}
    for sheet in audit.get("sheets") or []:
        if not isinstance(sheet, dict) or not sheet.get("file"):
            continue
        by_file[sheet["file"]] = sheet
    return by_file, audit


def build_census(folder: str, audit: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    fitz = load_fitz()
    if fitz is None:
        raise RuntimeError("缺少 PyMuPDF（fitz）。请在该 Python 环境安装：python3 -m pip install pymupdf")
    if not os.path.isdir(folder):
        raise RuntimeError("图纸目录不存在：" + str(folder))
    pdfs = sorted(name for name in os.listdir(folder) if name.lower().endswith(".pdf"))
    if not pdfs:
        raise RuntimeError("图纸目录里没有 PDF：" + folder)

    audit_by_file, _audit = audit_index(audit)
    sheets: List[Dict[str, Any]] = []
    for name in pdfs:
        path = os.path.join(folder, name)
        entry: Dict[str, Any] = {
            "file": name,
            "sizeKB": round(os.path.getsize(path) / 1024.0, 1),
            "pages": None,
            "totalSheets": None,
            "page": None,
            "titleNumber": None,
            "titleNumberSource": None,
            "auditTitleNumber": None,
            "auditName": None,
            "kind": None,
            "hasTitleBlock": False,
            "parseReason": None,
            "error": None,
        }
        audited = audit_by_file.get(name) or {}
        entry["auditTitleNumber"] = audited.get("titleNumber")
        entry["auditName"] = audited.get("name")
        entry["kind"] = audited.get("kind")
        try:
            doc = fitz.open(path)
            # 标题栏通常在第 1 页；多页 PDF 逐页记录（同图号多页也计入 present）
            doc_pages = doc.page_count
            entry["pages"] = doc_pages
            per_page = []
            for pno in range(doc_pages):
                try:
                    parsed = parse_sheet(doc[pno])
                except Exception as exc:  # noqa: BLE001
                    parsed = {"error": str(exc)[:200]}
                parsed["pageIndex"] = pno + 1
                per_page.append(parsed)
            doc.close()
            entry["sheetPages"] = per_page
            first = per_page[0] if per_page else {}
            if first.get("error"):
                entry["error"] = first["error"]
            entry["totalSheets"] = first.get("totalSheets")
            entry["page"] = first.get("page")
            entry["titleNumber"] = first.get("titleNumber")
            entry["titleNumberSource"] = first.get("titleNumberSource")
            entry["hasTitleBlock"] = bool(first.get("hasTitleBlock"))
            entry["parseReason"] = first.get("parseReason")
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)[:300]
        sheets.append(entry)

    # 图号级明细。注意：「共N张」是**产品级图纸套**的张数，同一 productCode 的 N 张
    # 会跨多个图号（如 R-8015B 的 00-MX/00/01-00/01-01/02-00/00-01/00-02 共 7 张），
    # 所以「单个图号组内缺页」不等于「整包缺页」。真正的缺页以 productSets 为准。
    groups: Dict[str, Dict[str, Any]] = {}
    unknown: List[Dict[str, Any]] = []
    for sheet in sheets:
        key = norm_code(sheet.get("titleNumber"))
        if not key:
            unknown.append({
                "file": sheet["file"],
                "reason": ("未解析到标题栏图号" if not sheet.get("error") else "PDF 打开/解析失败"),
                "totalSheets": sheet.get("totalSheets"),
                "page": sheet.get("page"),
                "auditTitleNumber": sheet.get("auditTitleNumber"),
                "detail": sheet.get("error") or sheet.get("parseReason") or "",
            })
            continue
        group = groups.setdefault(key, {
            "titleNumber": key,
            "productCode": product_code(key),
            "totalSheets": None,
            "presentPages": [],
            "missingPages": [],
            "coverage": None,
            "status": "unknown",
            "files": [],
            "names": [],
            "pagesDetail": [],
            "duplicatePageFiles": [],
        })
        group["files"].append(sheet["file"])
        if sheet.get("auditName"):
            group["names"].append(sheet["auditName"])
        if sheet.get("totalSheets") is not None:
            group["totalSheets"] = max(group["totalSheets"] or 0, sheet["totalSheets"])
        if sheet.get("page") is not None:
            group["presentPages"].append(sheet["page"])
            group["pagesDetail"].append({"file": sheet["file"], "page": sheet["page"]})
        else:
            group["pagesDetail"].append({"file": sheet["file"], "page": None,
                                         "reason": sheet.get("parseReason") or "页次缺失"})

    for key, group in groups.items():
        pages = sorted(set(group["presentPages"]))
        group["presentPages"] = pages
        total = group["totalSheets"]
        if total is None:
            group["status"] = "unknown-total"
            group["coverage"] = None
            group["missingPages"] = []
        else:
            group["missingPages"] = [i for i in range(1, total + 1) if i not in pages]
            group["coverage"] = round(len(pages) / total, 4) if total > 0 else None
            if not group["missingPages"] and pages:
                group["status"] = "complete"
            elif pages:
                group["status"] = "missing"
            else:
                group["status"] = "unknown-page"
        # 同一页次出现在多个文件里（重复副本）
        seen: Dict[int, Dict[str, int]] = {}
        for item in group["pagesDetail"]:
            if item["page"] is None:
                continue
            seen.setdefault(item["page"], {}).setdefault(item["file"], 0)
            seen[item["page"]][item["file"]] += 1
        group["duplicatePageFiles"] = [
            {"page": page, "files": sorted(files)} for page, files in sorted(seen.items())
            if len(files) > 1
        ]
        # 无图号但张次完全相同的表 → 疑似重复副本的线索
        for item in unknown:
            if item.get("totalSheets") is not None and item.get("page") is not None:
                if total == item["totalSheets"] and item["page"] in pages:
                    item.setdefault("likelyDuplicateOf", []).append(key)

    # 以 productCode（图号去掉最后段；R-8015B 与 R-8015 严格区分）为单位，
    # 把同一产品套的 N 张跨多个图号合并，判断整套图是否齐全。
    by_product: Dict[str, List[Dict[str, Any]]] = {}
    for group in groups.values():
        pcode = group.get("productCode")
        if not pcode:
            continue
        by_product.setdefault(pcode, []).append(group)

    assembly_titles = {norm_code(s.get("titleNumber")) for s in sheets
                       if (s.get("kind") == "assembly" or "总成" in (s.get("auditName") or ""))
                       and s.get("titleNumber")}
    root_code = norm_code(((audit or {}).get("tree") or {}).get("code"))
    primary_product = product_code(root_code) if root_code else None
    if not primary_product:
        assembly_products = [product_code(code) for code in assembly_titles if code]
        if assembly_products:
            primary_product = max(set(assembly_products), key=assembly_products.count)
    if not primary_product and by_product:
        primary_product = max(by_product, key=lambda code: len(by_product[code]))

    def _primary_n(group_list: List[Dict[str, Any]], product: str) -> Optional[int]:
        """
        该产品的主「共N张」：总成图所在张次优先，否则取出现最多的 N（平票取较大）
        """
        counts: Dict[int, int] = {}
        for group in group_list:
            total = group.get("totalSheets")
            if total is None:
                continue
            page_count = len({item["page"] for item in group["pagesDetail"]
                              if item.get("page") is not None}) or 1
            counts[total] = counts.get(total, 0) + max(1, page_count)
        if not counts:
            return None
        # 出现页数最多的 N 即主套张数（平票取较大 N；总成图所在张次会因多图号合并而占优）
        return max(counts.items(), key=lambda item: (item[1], item[0]))[0]

    product_sets: List[Dict[str, Any]] = []
    primary_set: Optional[Dict[str, Any]] = None
    variant_sets: List[Dict[str, Any]] = []
    borrowed_sets: List[Dict[str, Any]] = []
    for pcode in sorted(by_product):
        group_list = by_product[pcode]
        primary_n = _primary_n(group_list, pcode)
        if primary_n is None:
            continue
        pages: List[int] = []
        title_numbers: Dict[int, List[str]] = {}
        for group in group_list:
            if group.get("totalSheets") != primary_n:
                continue
            for item in group["pagesDetail"]:
                page = item.get("page")
                if page is None or page in pages:
                    continue
                pages.append(page)
                title_numbers.setdefault(page, []).append(group["titleNumber"])
        pages = sorted(pages)
        bucket = {
            "productCode": pcode,
            "totalSheets": primary_n,
            "presentPages": pages,
            "missingPages": [i for i in range(1, primary_n + 1) if i not in pages],
            "coverage": round(len(pages) / primary_n, 4) if primary_n > 0 else None,
            "titleNumbers": {str(k): sorted(set(v)) for k, v in sorted(title_numbers.items())},
            "files": [group["files"] for group in group_list
                      if group.get("totalSheets") == primary_n],
            "primary": pcode == primary_product,
        }
        bucket["files"] = [name for names in bucket["files"] for name in names]
        bucket["status"] = ("complete" if not bucket["missingPages"] else
                            ("missing" if pages else "empty"))
        product_sets.append(bucket)
        if pcode == primary_product:
            primary_set = bucket
        else:
            borrowed_sets.append(bucket)
        # 同一产品代号但「共N张」与主套不同的页 → 变体/借用页，单独列出
        for group in group_list:
            total = group.get("totalSheets")
            if total is None or total == primary_n:
                continue
            pages2 = [item["page"] for item in group["pagesDetail"] if item.get("page")]
            variant_sets.append({
                "productCode": pcode,
                "totalSheets": total,
                "titleNumber": group["titleNumber"],
                "presentPages": sorted(set(pages2)),
                "missingPages": [i for i in range(1, total + 1) if i not in set(pages2)],
                "coverage": round(len(set(pages2)) / total, 4) if total > 0 else None,
                "files": group["files"],
                "note": "该图号属于主产品代号，但标题栏「共N张」与主套不同（借用页/变体页）",
            })

    # 完整重复副本（同图号 + 同张次 + 同 N）：只保留一份计数，其余标 duplicateOf
    duplicate_sheets: List[Dict[str, Any]] = []
    seen_sheets: Dict[Tuple[str, int, Optional[int]], str] = {}
    for group in groups.values():
        for item in group["pagesDetail"]:
            page = item.get("page")
            if page is None:
                continue
            key = (group["titleNumber"], page, group["totalSheets"])
            canonical = seen_sheets.get(key)
            if canonical:
                duplicate_sheets.append({"file": item["file"], "duplicateOf": canonical,
                                         "titleNumber": group["titleNumber"], "page": page})
            else:
                seen_sheets[key] = item["file"]

    # 带图号但 N/M 无法判定的，也算「无法判定项」；无图号的在上一段已记录。
    for group in groups.values():
        if group["status"] not in ("unknown-total", "unknown-page"):
            continue
        unknown.append({
            "file": ", ".join(group["files"]),
            "titleNumber": group["titleNumber"],
            "reason": ("标题栏「共N张」未解析到数字" if group["status"] == "unknown-total"
                       else "标题栏「第M张」未解析到数字"),
            "totalSheets": group["totalSheets"],
            "page": (group["presentPages"][0] if group["presentPages"] else None),
            "auditTitleNumber": None,
            "detail": "；".join(item.get("reason") or "" for item in group["pagesDetail"])[:200],
        })

    # 图号组补充：它属于哪个产品套、该套的覆盖情况（避免把同名图号误当缺页）
    for group in groups.values():
        group["productSetTotalSheets"] = None
        group["productSetPresentPages"] = []
        group["productSetMissingPages"] = []
        for bucket in product_sets:
            if bucket["productCode"] != group.get("productCode"):
                continue
            group["productSetTotalSheets"] = bucket["totalSheets"]
            group["productSetPresentPages"] = bucket["presentPages"]
            group["productSetMissingPages"] = bucket["missingPages"]
            break
        group["note"] = ("「共%s张」是该产品图纸套的张数：同一 productCode 的 N 张跨多张图，"
                         "本组只含该图号可见页；整包缺页请见 productSets。"
                         % (group["totalSheets"] if group["totalSheets"] is not None else "?"))

    sorted_groups = sorted(groups.values(), key=lambda g: (g["status"] != "missing",
                                                          -len(g["missingPages"]),
                                                          g["titleNumber"]))
    groups_missing = [g for g in sorted_groups if g["missingPages"]]
    unknown_sorted = sorted(unknown, key=lambda u: str(u.get("file")))

    primary_missing = list((primary_set or {}).get("missingPages") or [])
    borrowed_missing = sum(len(bucket["missingPages"]) for bucket in borrowed_sets)
    variant_missing = sum(len(bucket["missingPages"]) for bucket in variant_sets)
    summary = {
        "pdfFiles": len(sheets),
        "sheetsWithTitleBlock": sum(1 for s in sheets if s.get("hasTitleBlock")),
        "sheetsWithTitleNumber": sum(1 for s in sheets if s.get("titleNumber")),
        # 产品套口径（正确语义）
        "primaryProductCode": (primary_set or {}).get("productCode") or primary_product,
        "primaryTotalSheets": (primary_set or {}).get("totalSheets"),
        "primaryPresentPages": (primary_set or {}).get("presentPages") or [],
        "primaryCoverage": (primary_set or {}).get("coverage"),
        "primaryMissingPages": primary_missing,
        "missingPageCountPrimary": len(primary_missing),
        "borrowedSets": [{
            "productCode": bucket["productCode"],
            "totalSheets": bucket["totalSheets"],
            "presentPages": bucket["presentPages"],
            "missingPages": bucket["missingPages"],
            "coverage": bucket["coverage"],
        } for bucket in sorted(borrowed_sets,
                               key=lambda b: (-len(b["missingPages"]), b["productCode"]))],
        "missingPageCountBorrowed": borrowed_missing,
        "variantSets": [{
            "productCode": bucket["productCode"],
            "totalSheets": bucket["totalSheets"],
            "titleNumber": bucket["titleNumber"],
            "presentPages": bucket["presentPages"],
            "missingPages": bucket["missingPages"],
            "coverage": bucket["coverage"],
        } for bucket in variant_sets],
        "missingPageCountVariant": variant_missing,
        "missingPageCount": len(primary_missing) + borrowed_missing + variant_missing,
        # 图号级明细 / 兼容字段
        "groups": len(sorted_groups),
        "groupsWithMissingPages": len(groups_missing),
        "missingByGroup": [{
            "titleNumber": g["titleNumber"], "totalSheets": g["totalSheets"],
            "presentPages": g["presentPages"], "missingPages": g["missingPages"],
            "coverage": g["coverage"],
        } for g in groups_missing],
        "productSets": product_sets,
        "sheetSets": product_sets,
        "duplicates": duplicate_sheets,
        "duplicateTitleNumbers": [
            {"titleNumber": g["titleNumber"], "files": g["files"]} for g in sorted_groups
            if len(g["files"]) > 1
        ],
        "unknownCount": len(unknown_sorted),
        "unknown": unknown_sorted,
        "note": "「共N张 第M张」的 N 是产品级图纸套的张数；同一 productCode 的 N 张会跨多个"
                "图号，所以图号组内缺页不代表整包缺页。整包是否齐全看 productSets："
                "主产品 primaryProductCode 一套 + 借用件/外购件子套 borrowedSets。"
                "missingPageCount = 主套 + 借用子套 + 变体页 的缺页合计。",
    }

    return {
        "schema": SCHEMA,
        "folder": os.path.abspath(folder),
        "generatedAt": int(time.time() * 1000),
        "python": sys.version.split()[0],
        "summary": summary,
        "groups": sorted_groups,
        "productSets": product_sets,
        "sheets": sheets,
        "unknown": unknown_sorted,
        "sheetSets": product_sets,
    }


def pages_text(pages: Sequence[int]) -> str:
    if not pages:
        return "-"
    return ", ".join(str(p) for p in pages)


def render_markdown(result: Dict[str, Any]) -> str:
    summary = result["summary"]
    lines: List[str] = []
    lines.append("# 图纸张次 / 缺页审计（sheet census）")
    lines.append("")
    lines.append("- 图纸目录：`%s`" % result["folder"])
    lines.append("- PDF 数量：%d｜解析到「共N张 第M张」：%d｜解析到标题栏图号：%d" % (
        summary["pdfFiles"], summary["sheetsWithTitleBlock"], summary["sheetsWithTitleNumber"]))
    lines.append("- **产品套口径**：「共N张」是产品级图纸套的张数，同一 productCode 的 N 张跨多个图号。")
    lines.append("")
    lines.append("## 一、整包结论（产品套口径）")
    lines.append("")
    primary_code = summary.get("primaryProductCode")
    if primary_code:
        lines.append("- 主产品套：**%s** 共 %s 张，现有页次 %s，缺页 %s，覆盖率 %s" % (
            primary_code, summary.get("primaryTotalSheets"),
            pages_text(summary.get("primaryPresentPages") or []),
            pages_text(summary.get("primaryMissingPages") or []),
            ("%.1f%%" % (float(summary.get("primaryCoverage") or 0) * 100))
            if summary.get("primaryCoverage") is not None else "?"))
    lines.append("- 主产品套缺页：%s 页｜借用件/外购件子套缺页：%s 页｜主产品代号下的变体/借用页缺页：%s 页｜合计 %s 页" % (
        summary.get("missingPageCountPrimary"), summary.get("missingPageCountBorrowed"),
        summary.get("missingPageCountVariant"), summary.get("missingPageCount")))
    lines.append("- 无法判定项：%s 项（无图号或 N/M 缺失，不计入缺页）" % summary.get("unknownCount"))
    lines.append("")
    lines.append("### 借用件 / 外购件子套（真正缺页的来源）")
    lines.append("")
    if not summary.get("borrowedSets"):
        lines.append("（无）")
    else:
        lines.append("| 产品代号 | 共N张 | 现有页次 | 缺页 | 覆盖率 |")
        lines.append("|---|---|---|---|---|")
        for bucket in summary.get("borrowedSets") or []:
            lines.append("| %s | %s | %s | %s | %s |" % (
                bucket["productCode"], bucket["totalSheets"],
                pages_text(bucket["presentPages"]), pages_text(bucket["missingPages"]),
                ("%.1f%%" % (float(bucket["coverage"] or 0) * 100))))
    if summary.get("variantSets"):
        lines.append("")
        lines.append("### 主产品代号下的变体/借用页（不与借用子套混计）")
        lines.append("")
        lines.append("| 产品代号 | 图号 | 共N张 | 现有页次 | 缺页 | 覆盖率 |")
        lines.append("|---|---|---|---|---|---|")
        for bucket in summary["variantSets"]:
            lines.append("| %s | %s | %s | %s | %s | %s |" % (
                bucket["productCode"], bucket.get("titleNumber"), bucket["totalSheets"],
                pages_text(bucket["presentPages"]), pages_text(bucket["missingPages"]),
                ("%.1f%%" % (float(bucket["coverage"] or 0) * 100))))
    lines.append("")
    lines.append("## 二、每个产品套的覆盖")
    lines.append("")
    lines.append("| 产品代号 | 共N张 | 现有页次 | 缺页 | 覆盖率 | 是否主产品 | 页次→图号 |")
    lines.append("|---|---|---|---|---|---|---|")
    for bucket in result.get("productSets") or []:
        mapping = "<br>".join("%s:%s" % (page, "/".join(titles))
                              for page, titles in bucket.get("titleNumbers", {}).items())
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            bucket["productCode"], bucket["totalSheets"],
            pages_text(bucket["presentPages"]), pages_text(bucket["missingPages"]),
            ("%.1f%%" % (float(bucket["coverage"] or 0) * 100)),
            "是" if bucket.get("primary") else "否", mapping))
    lines.append("")
    lines.append("## 三、按图号明细（同一 productCode 的 N 张跨多张图，组内缺页不是整包缺页）")
    lines.append("")
    lines.append("| 图号 | 产品代号 | 本图号共N张 | 本图号页次 | 本图号缺页 | 整包页次 | 整包缺页 | 文件 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for group in result["groups"]:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            group["titleNumber"], group.get("productCode") or "-",
            group["totalSheets"] if group["totalSheets"] is not None else "?",
            pages_text(group["presentPages"]),
            pages_text(group["missingPages"]),
            pages_text(group.get("productSetPresentPages") or []),
            pages_text(group.get("productSetMissingPages") or []),
            "<br>".join(group["files"])))
    lines.append("")
    lines.append("## 四、无法判定项 / 重复副本")
    lines.append("")
    if not result["unknown"]:
        lines.append("（无）")
    else:
        lines.append("| 文件 | 原因 | 共N张 | 页次 | audit 图号 | 备注 |")
        lines.append("|---|---|---|---|---|---|")
        for item in result["unknown"]:
            dup = ("；疑似与 %s 重复副本" % ", ".join(item["likelyDuplicateOf"])
                   if item.get("likelyDuplicateOf") else "")
            lines.append("| %s | %s | %s | %s | %s | %s |" % (
                item["file"], item["reason"],
                item.get("totalSheets") if item.get("totalSheets") is not None else "?",
                item.get("page") if item.get("page") is not None else "?",
                item.get("auditTitleNumber") or "-",
                (item.get("detail") or "") + dup))
    if summary.get("duplicates"):
        lines.append("")
        lines.append("完整重复副本（同图号+同页次，只计 1 份）：")
        for item in summary["duplicates"]:
            lines.append("- `%s` = `%s` 的副本（%s 第 %s 张）" % (
                item["file"], item["duplicateOf"], item["titleNumber"], item["page"]))
    lines.append("")
    lines.append("## 五、方法与口径")
    lines.append("")
    lines.append("- 图号取自标题栏区域（共/第 行附近、页面右侧），优先取字号最大的 code-like 文本；"
                 "取不到时记为 unknown，不用文件名猜图号。")
    lines.append("- N/M 用两种方法解析并互相兜底：①整行文本正则 ②按 x 排序后 共→数字→张/页、第→数字→张/页。")
    lines.append("- 产品套 = productCode（图号去掉最后段，R-8015B 与 R-8015 不合并）+ 该产品的主「共N张」；"
                 "同一 productCode 的 N 张会把各图号的第 M 张合并起来判断覆盖。")
    lines.append("- 借用件/外购件子套（如 R-6019D / R-8009 / R-8006 / R-8015）是独立产品套，"
                 "它们在主产品里作为借用件出现，本目录通常只有少数几张（借用单页），因此缺页多。")
    lines.append("- 缺页是**证据**而非失败：下游对依赖缺页图纸的参数标显式假设（assumption），"
                 "例如 TBF 阀/G77 的装配/配合页缺失 → 阀组安装方向只能按族关系假设。")
    lines.append("")
    return "\n".join(lines)


def run(config: Dict[str, Any]) -> Dict[str, Any]:
    folder = config.get("path")
    if not folder or not os.path.isdir(str(folder)):
        raise RuntimeError("图纸目录不存在：" + str(folder))
    output_dir = config.get("outputDir") or os.path.join(os.getcwd(), "sheet-census-out")
    audit = None
    audit_path = config.get("auditJson")
    if audit_path and os.path.isfile(str(audit_path)):
        with open(str(audit_path), "r", encoding="utf-8") as handle:
            audit = json.load(handle)
    result = build_census(str(folder), audit)

    os.makedirs(output_dir, exist_ok=True)
    json_path = os.path.abspath(os.path.join(output_dir, "sheet-census.json"))
    md_path = os.path.abspath(os.path.join(output_dir, "sheet-census.md"))
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(result))

    summary = result["summary"]
    recap = {
        "ok": True,
        "folder": result["folder"],
        "sheetCensusJson": json_path,
        "sheetCensusMd": md_path,
        "pdfFiles": summary["pdfFiles"],
        "primaryProductCode": summary.get("primaryProductCode"),
        "primaryTotalSheets": summary.get("primaryTotalSheets"),
        "primaryPresentPages": summary.get("primaryPresentPages"),
        "primaryCoverage": summary.get("primaryCoverage"),
        "primaryMissingPages": summary.get("primaryMissingPages"),
        "missingPageCountPrimary": summary.get("missingPageCountPrimary"),
        "borrowedSets": summary.get("borrowedSets"),
        "missingPageCountBorrowed": summary.get("missingPageCountBorrowed"),
        "variantSets": summary.get("variantSets"),
        "missingPageCount": summary.get("missingPageCount"),
        "groups": summary.get("groups"),
        "groupsWithMissingPages": summary.get("groupsWithMissingPages"),
        "unknownCount": summary.get("unknownCount"),
        "productSets": summary.get("productSets"),
        "missingByGroup": summary.get("missingByGroup"),
        "unknown": summary.get("unknown"),
    }
    return recap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if not args:
        print("usage: drawing_sheet_census.py '<json-config>'", file=sys.stderr)
        print('  json-config = {"path":"<图纸目录>","outputDir":"<目录>","auditJson":"<可选>"}',
              file=sys.stderr)
        return 2
    try:
        config = json.loads(args[0])
    except json.JSONDecodeError as exc:
        print("配置 JSON 解析失败：" + str(exc), file=sys.stderr)
        return 2
    try:
        recap = run(config)
        print(json.dumps({k: recap.get(k) for k in (
            "sheetCensusJson", "pdfFiles", "primaryProductCode", "primaryCoverage",
            "primaryMissingPages", "missingPageCountPrimary", "missingPageCountBorrowed",
            "missingPageCount", "unknownCount")}, ensure_ascii=False, indent=1))
        print(MARKER + " " + json.dumps(recap, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        payload = {"ok": False, "error": str(exc),
                   "trace": traceback.format_exc(limit=3)}
        print(MARKER + " " + json.dumps(payload, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
