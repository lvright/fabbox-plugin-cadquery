"""
审计一个 DWG/DXF 图纸目录（通用）。

对每个 .dwg/.dxf 文件：先转换 DWG，再用 drawing_dxf.extract() 提取标题栏/明细表/视图，
最后生成轻量图纸集审计：BOM 代号覆盖、重复图号、缺 BOM/标题栏的文件。该工具不绑定 PDF
"""
import json
import os
import re
import sys
import time
import traceback

MARKER = "FABBOX_DXF_AUDIT_RESULT "


def norm(code):
    return re.sub(r"[^0-9A-Z]", "", str(code or "").upper())


def loose(code):
    raw = re.sub(r"(?<=\d)[Bb](?=[-_]|$)", "", str(code or ""))
    return norm(raw)


def is_purchased(note):
    return "外购" in str(note or "")


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: drawing_dxf_audit.py <json-config>")
    config = json.loads(sys.argv[1])
    folder = config.get("path")
    output_dir = config.get("outputDir")
    if not folder or not os.path.isdir(folder):
        raise SystemExit("目录不存在：" + str(folder))
    os.makedirs(output_dir, exist_ok=True)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import drawing_dxf

    files = sorted(name for name in os.listdir(folder) if name.lower().endswith((".dwg", ".dxf")))
    sheets = []
    for name in files[:40]:
        source = os.path.join(folder, name)
        try:
            data = drawing_dxf.extract(source, output_dir, render_preview=False)
            view_items = data.get("views") or []
            degraded = [
                {"viewIndex": view.get("index"), "source": view.get("profileSource"), "openEnds": view.get("openEnds")}
                for view in view_items if not view.get("profileClosed", True)
            ]
            sheets.append({
                "file": name,
                "title": data.get("title") or {},
                "bom": data.get("bom") or [],
                "views": data.get("viewCount", 0),
                "profiles": {"closed": len(view_items) - len(degraded), "total": len(view_items)},
                "degradedProfiles": degraded,
                "warnings": data.get("warnings") or [],
                "ok": True,
            })
        except Exception as exc:
            sheets.append({"file": name, "ok": False, "error": str(exc)[:500], "title": {}, "bom": [], "warnings": []})

    bom_sheets = [sheet for sheet in sheets if sheet.get("bom")]
    primary = max(bom_sheets, key=lambda sheet: len(sheet["bom"])) if bom_sheets else None
    mechanical = [row for row in (primary["bom"] if primary else []) if row.get("qty") is not None and not is_purchased(row.get("note"))]
    purchased = [row for row in (primary["bom"] if primary else []) if is_purchased(row.get("note"))]
    drawings = {}
    for sheet in sheets:
        number = (sheet.get("title") or {}).get("number")
        if number:
            drawings.setdefault(norm(number), []).append(sheet["file"])

    coverage = []
    for row in mechanical:
        hits = drawings.get(norm(row.get("code")), [])
        match = "exact" if hits else None
        if not hits:
            candidates = [name for key, names in drawings.items() if loose(key) == loose(row.get("code")) for name in names]
            if len(candidates) == 1:
                hits = candidates
                match = "loose"
        coverage.append({
            "code": row.get("code"),
            "name": row.get("name"),
            "qty": row.get("qty"),
            "drawings": hits,
            "covered": bool(hits),
            "match": match,
        })
    missing = [item for item in coverage if not item["covered"]]
    conflicts = []
    by_number = {}
    for sheet in sheets:
        number = (sheet.get("title") or {}).get("number")
        if number:
            by_number.setdefault(norm(number), []).append(sheet["file"])
    for key, names in by_number.items():
        if len(names) > 1:
            conflicts.append({"type": "duplicate-title", "files": names})
    no_bom = [sheet["file"] for sheet in sheets if sheet.get("ok") and not sheet.get("bom")]
    no_title = [sheet["file"] for sheet in sheets if sheet.get("ok") and not (sheet.get("title") or {}).get("number")]
    failed = [{"file": sheet["file"], "error": sheet.get("error")} for sheet in sheets if not sheet.get("ok")]

    summary = {
        "files": len(files),
        "parsed": sum(1 for sheet in sheets if sheet.get("ok")),
        "mechanicalItems": len(mechanical),
        "purchasedItems": len(purchased),
        "withDrawings": sum(1 for item in coverage if item["covered"]),
        "missing": len(missing),
        "conflicts": len(conflicts),
        "noBom": len(no_bom),
        "noTitle": len(no_title),
        "failed": len(failed),
        "degradedProfiles": sum(len(sheet.get("degradedProfiles") or []) for sheet in sheets),
        "bomSource": primary["file"] if primary else None,
    }
    result = {
        "folder": os.path.abspath(folder),
        "generatedAt": int(time.time() * 1000),
        "summary": summary,
        "sheets": [{key: sheet.get(key) for key in ("file", "ok", "error", "title", "bom", "views", "profiles", "degradedProfiles", "warnings")} for sheet in sheets],
        "bom": {"source": primary["file"] if primary else None, "mechanical": mechanical, "purchased": purchased},
        "coverage": coverage,
        "missingDrawings": missing,
        "conflicts": conflicts,
        "noBomFiles": no_bom,
        "noTitleFiles": no_title,
        "failedFiles": failed,
        "notes": [
            "DWG/DXF 审计为通用轻量版：标题栏/BOM 依赖文字实体，块属性/minimal DXF 可能丢失。",
            "图纸集没有 BOM 时只输出每张图的标题/视图统计，不做覆盖判定。",
        ],
    }
    with open(os.path.join(output_dir, "dxf-audit.json"), "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    with open(os.path.join(output_dir, "dxf-bom.json"), "w", encoding="utf-8") as handle:
        json.dump(result["bom"], handle, ensure_ascii=False, indent=2)

    lines = ["# DWG/DXF 图纸集审计", "", "- 目录：`" + result["folder"] + "`", "- 文件：%d | 解析成功：%d" % (summary["files"], summary["parsed"])]
    if primary:
        lines += ["- 主 BOM：%s（机械件 %d / 外购 %d）" % (primary["file"], len(mechanical), len(purchased)),
                  "- 有图：%d / 机械件 %d；缺图：%d" % (summary["withDrawings"], len(mechanical), len(missing))]
    else:
        lines.append("- 未识别到 BOM 表（可能只有单件图或 BOM 为块属性）")
    if no_bom:
        lines.append("- 无 BOM 文件：%d（%s）" % (len(no_bom), "、".join(no_bom[:8])))
    if no_title:
        lines.append("- 无图号文件：%d（%s）" % (len(no_title), "、".join(no_title[:8])))
    if failed:
        lines.append("- 解析失败：%d" % len(failed))
    if summary["degradedProfiles"]:
        degraded_files = [sheet["file"] for sheet in sheets if sheet.get("degradedProfiles")]
        lines.append("- 轮廓未闭合视图：%d（%s）" % (summary["degradedProfiles"], "、".join(degraded_files[:8])))
    if missing:
        lines.append("")
        lines.append("## 缺失图纸")
        for item in missing:
            lines.append("- **%s**（%s，数量 %s）" % (item.get("name") or "", item.get("code") or "", item.get("qty")))
    if conflicts:
        lines.append("")
        lines.append("## 冲突")
        for item in conflicts:
            lines.append("- 重复图号：" + "、".join(item["files"]))
    lines.append("")
    lines.append("## 文件")
    for sheet in sheets:
        if not sheet.get("ok"):
            lines.append("- " + sheet["file"] + "：失败 " + str(sheet.get("error"))[:120])
        else:
            title = sheet.get("title") or {}
            profile_note = ""
            if sheet.get("degradedProfiles"):
                profile_note = " | 轮廓未闭合 %d/%d" % (
                    len(sheet["degradedProfiles"]), (sheet.get("profiles") or {}).get("total", 0))
            lines.append("- %s | 图号 %s | 名称 %s | 视图 %d | BOM %d%s" % (
                sheet["file"], title.get("number") or "-", title.get("name") or "-", sheet.get("views") or 0, len(sheet.get("bom") or []), profile_note))
    with open(os.path.join(output_dir, "dxf-audit.md"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))
    print(MARKER + json.dumps({"ok": True, "summary": summary, "outputDir": output_dir}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=3)}, ensure_ascii=False))
        sys.exit(1)
