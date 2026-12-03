"""
生成 drawing_reconstruct 验收用的自包含 DXF 夹具（不依赖任何外部图纸库）。

用例：
plate     100×60×10 板，4×Ø6 通孔 + 中央 Ø20 通孔，三视图（主/俯/左）+ 图框 + 标题栏
single    只有一个 80×50 视图、无任何尺寸标注、未声明单位的 DXF（负例：必须 needsReview）

命令行：
python3 make-drawing-fixtures.py --outdir <dir> [--case plate|single|all]

产物：<outdir>/plate-3view.dxf、<outdir>/single-view-no-dims.dxf，并打印一行 JSON 真值
"""
import argparse
import json
import os
import sys

MARKER = "FIXTURE_RESULT "


def require_ezdxf():
    try:
        import ezdxf
    except Exception as exc:  # noqa: BLE001 - 夹具生成需要明确报错
        raise SystemExit("夹具需要 ezdxf：python3 -m pip install ezdxf（" + str(exc) + "）")
    return ezdxf


def add_line(msp, x1, y1, x2, y2, layer="OUTLINE"):
    msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": layer})


def add_rect(msp, x0, y0, x1, y1, layer="OUTLINE"):
    add_line(msp, x0, y0, x1, y0, layer)
    add_line(msp, x1, y0, x1, y1, layer)
    add_line(msp, x1, y1, x0, y1, layer)
    add_line(msp, x0, y1, x0, y0, layer)


def add_text(msp, text, x, y, height=3.0, layer="DIM"):
    msp.add_text(text, dxfattribs={"height": height, "layer": layer}).set_placement((x, y))


def make_plate(path):
    """
    三视图：主视 100×60（5 个孔）、俯视 100×10、左视 10×60，外加图框与标题栏
    """
    ezdxf = require_ezdxf()
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # 毫米
    doc.header["$MEASUREMENT"] = 1
    msp = doc.modelspace()
    # 图框与标题栏（左下角原点、y 向上）。标题栏放在右侧空白区，避免压住左视图的线，
    # 否则多视图重建核心会因「视图轮廓闭合降级」误报 needsReview。
    add_rect(msp, -20, -20, 340, 150, "FRAME")
    add_rect(msp, 260, -20, 340, 12, "FRAME")
    add_text(msp, "EK86J-MBF4", 270, -14, 3.5, "TITLE")
    add_text(msp, "测试主板支架", 270, -7, 3.5, "TITLE")
    add_text(msp, "Q235 T10", 298, -14, 2.5, "TITLE")
    # 主视图（front）：100×60，4×Ø6 + 中央 Ø20
    add_rect(msp, 0, 0, 100, 60)
    for cx, cy in ((20, 15), (80, 15), (20, 45), (80, 45)):
        msp.add_circle((cx, cy), 3.0, dxfattribs={"layer": "HOLE"})
    msp.add_circle((50, 30), 10.0, dxfattribs={"layer": "HOLE"})
    # 俯视图（top）：100×10，位于主视图正上方
    add_rect(msp, 0, 100, 100, 110)
    # 左视图（right）：10×60，位于主视图右侧
    add_rect(msp, 180, 0, 190, 60)
    # 尺寸文字（用于 IR dimensions 与尺寸一致性检查）
    add_text(msp, "100", 42, -6)
    add_text(msp, "60", -12, 26)
    add_text(msp, "10", 42, 94)
    add_text(msp, "Ø6", 26, 8)
    add_text(msp, "Ø20", 42, 24)
    add_text(msp, "比例 1:1", 270, 4, 2.5, "TITLE")
    doc.saveas(path)
    return {
        "case": "plate",
        "path": path,
        "expected": {
            "bboxMm": [100.0, 60.0, 10.0],
            "holeCount": 5,
            "holeDiameters": [6.0, 6.0, 6.0, 6.0, 20.0],
            "viewCount": 3,
            "volumeMm3": 100 * 60 * 10
            - 4 * 3.141592653589793 * 3.0 * 3.0 * 10
            - 3.141592653589793 * 10.0 * 10.0 * 10,
        },
    }


def make_single(path):
    """
    负例：单视图、无尺寸、未声明单位；不允许伪造毫米/制造声明
    """
    ezdxf = require_ezdxf()
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 0  # 未定义单位
    msp = doc.modelspace()
    add_rect(msp, 0, 0, 80, 50)
    msp.add_circle((20, 25), 4.0, dxfattribs={"layer": "HOLE"})
    msp.add_circle((60, 25), 4.0, dxfattribs={"layer": "HOLE"})
    # 故意不给任何尺寸标注/比例文字
    doc.saveas(path)
    return {
        "case": "single",
        "path": path,
        "expected": {"needsReview": True, "fabricatedMmForbidden": True},
    }


def make_raster(path):
    """
    栅格夹具：10 px/mm 的 100×60 板线稿（4×Ø6 + Ø20 孔），底部留白处标 100 与 Ø20
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("栅格夹具需要 Pillow：" + str(exc))
    scale = 10.0  # px per mm
    margin_left, margin_top, margin_bottom = 60, 60, 150
    width_px = int(margin_left + 100 * scale + 60)
    height_px = int(margin_top + 60 * scale + margin_bottom)
    image = Image.new("RGB", (width_px, height_px), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    x0, y0 = margin_left, margin_top
    draw.rectangle([x0, y0, x0 + 100 * scale, y0 + 60 * scale], outline=(0, 0, 0), width=3)
    for cx, cy, radius_mm in ((20, 15, 3), (80, 15, 3), (20, 45, 3), (80, 45, 3), (50, 30, 10)):
        px, py, radius_px = x0 + cx * scale, y0 + (60 - cy) * scale, radius_mm * scale
        draw.ellipse([px - radius_px, py - radius_px, px + radius_px, py + radius_px], outline=(0, 0, 0), width=3)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 64)
    except Exception:  # noqa: BLE001 - 无字体时用默认字体，OCR 夹具可能识别不到但不影响几何断言
        font = ImageFont.load_default()
    draw.text((x0 + 100, y0 + 60 * scale + 40), "100", fill=(0, 0, 0), font=font)
    draw.text((x0 + 420, y0 + 60 * scale + 40), "Ø20", fill=(0, 0, 0), font=font)
    image.save(path)
    return {
        "case": "raster",
        "path": path,
        "scalePxPerMm": scale,
        "expected": {
            "bboxMm": [100.0, 60.0, 10.0],
            "holeCount": 5,
            "mmPerPixel": 1.0 / scale,
            "ocrDimension": 100.0,
            "volumeMm3": 100 * 60 * 10
            - 4 * 3.141592653589793 * 3.0 * 3.0 * 10
            - 3.141592653589793 * 10.0 * 10.0 * 10,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--case", default="all", choices=["plate", "single", "raster", "all"])
    args = parser.parse_args(argv)
    outdir = os.path.abspath(args.outdir)
    os.makedirs(outdir, exist_ok=True)
    results = []
    if args.case in ("plate", "all"):
        results.append(make_plate(os.path.join(outdir, "plate-3view.dxf")))
    if args.case in ("single", "all"):
        results.append(make_single(os.path.join(outdir, "single-view-no-dims.dxf")))
    if args.case in ("raster", "all"):
        results.append(make_raster(os.path.join(outdir, "plate-raster.png")))
    print(MARKER + json.dumps({"ok": True, "outdir": outdir, "cases": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - CLI 失败必须非 0
        print("fixture 生成失败：" + str(exc), file=sys.stderr)
        sys.exit(1)
