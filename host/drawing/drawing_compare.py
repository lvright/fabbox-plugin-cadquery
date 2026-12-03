"""
3D → 2D 重投影对比（Fabbox 阶段 D）。

加载 STEP 模型，按指定方向渲染隐藏线消除（HLR）正交投影并栅格化，再与 drawing_views.py
产出的源图纸视图 PNG 对比；输出叠加图 PNG 与指标 JSON。

这是几何合理性检查，不能替代人工查看叠加图
"""
import json
import math
import os
import sys
import traceback

MARKER = "FABBOX_DRAWCOMPARE_RESULT "

DIRECTIONS = {
    "front": (1, 0, 0),
    "back": (-1, 0, 0),
    "top": (0, 0, 1),
    "bottom": (0, 0, -1),
    "left": (0, -1, 0),
    "right": (0, 1, 0),
    "iso": (1, -1, 1),
}


def load_masks(step_path, drawing_png, direction, out_dir):
    import fitz
    import numpy as np
    import cv2
    import cadquery as cq
    from cadquery.occ_impl.exporters.svg import getSVG

    shape = cq.importers.importStep(step_path)
    solid = shape.val()
    svg = getSVG(solid, {
        "width": 1400,
        "height": 1400,
        "marginLeft": 20,
        "marginTop": 20,
        "showAxes": False,
        "strokeWidth": 1.4,
        "projectionDir": tuple(direction),
    })
    svg_path = os.path.join(out_dir, "model-projection.svg")
    with open(svg_path, "w", encoding="utf-8") as handle:
        handle.write(svg)
    doc = fitz.open(svg_path)
    pix = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
    model_png = os.path.join(out_dir, "model-projection.png")
    pix.save(model_png)
    doc.close()

    model_gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if model_gray.shape[2] >= 3:
        model_gray = cv2.cvtColor(model_gray, cv2.COLOR_RGB2GRAY)
    else:
        model_gray = model_gray[:, :, 0]
    drawing_gray = cv2.imread(drawing_png, cv2.IMREAD_GRAYSCALE)
    if drawing_gray is None:
        raise RuntimeError("无法读取图纸视图 PNG：" + drawing_png)

    model_mask = (model_gray < 200).astype(np.uint8)
    drawing_mask = (drawing_gray < 200).astype(np.uint8)

    def crop(mask):
        ys, xs = np.nonzero(mask)
        if len(xs) == 0:
            return mask
        return mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]

    model_crop = crop(model_mask)
    drawing_crop = crop(drawing_mask)
    if model_crop.size == 0 or drawing_crop.size == 0:
        raise RuntimeError("视图为空，无法对比")
    model_h, model_w = model_crop.shape
    draw_h, draw_w = drawing_crop.shape
    return model_crop, drawing_crop, model_png, {
        "modelCropPx": [int(model_w), int(model_h)],
        "drawingCropPx": [int(draw_w), int(draw_h)],
        "aspectModel": round(model_w / model_h, 4) if model_h else None,
        "aspectDrawing": round(draw_w / draw_h, 4) if draw_h else None,
    }


def compare_masks(model_mask, drawing_mask, out_dir):
    import numpy as np
    import cv2

    kernel = np.ones((3, 3), np.uint8)
    model_d = cv2.dilate(model_mask, kernel, iterations=1)
    drawing_d = cv2.dilate(drawing_mask, kernel, iterations=1)
    intersection = np.logical_and(model_d, drawing_d).sum()
    union = np.logical_or(model_d, drawing_d).sum()
    iou = float(intersection / union) if union else 0.0

    # 每个图纸边缘像素到最近模型边缘像素的距离
    model_inv = (1 - model_d).astype(np.uint8)
    dist_to_model = cv2.distanceTransform(model_inv, cv2.DIST_L2, 3)
    drawing_pixels = drawing_mask > 0
    model_pixels = model_mask > 0
    chamfer_drawing = float(dist_to_model[drawing_pixels].mean()) if drawing_pixels.any() else 0.0
    coverage_drawing = float((dist_to_model[drawing_pixels] <= 3).mean()) if drawing_pixels.any() else 0.0

    model_inv2 = (1 - drawing_d).astype(np.uint8)
    dist_to_drawing = cv2.distanceTransform(model_inv2, cv2.DIST_L2, 3)
    chamfer_model = float(dist_to_drawing[model_pixels].mean()) if model_pixels.any() else 0.0
    coverage_model = float((dist_to_drawing[model_pixels] <= 3).mean()) if model_pixels.any() else 0.0

    h, w = drawing_mask.shape
    overlay = np.full((h, w, 3), 255, dtype=np.uint8)
    overlay[drawing_mask > 0] = (255, 0, 0)      # 源图纸 = 蓝色（BGR）
    overlay[model_mask > 0] = (0, 0, 255)        # 模型投影 = 红色
    both = np.logical_and(drawing_mask > 0, model_mask > 0)
    overlay[both] = (0, 128, 0)                  # 重合 = 绿色
    overlay_path = os.path.join(out_dir, "overlay.png")
    cv2.imwrite(overlay_path, overlay)

    diagonal = math.hypot(w, h)
    return {
        "iou": round(iou, 4),
        "coverageDrawing": round(coverage_drawing, 4),
        "coverageModel": round(coverage_model, 4),
        "chamferDrawingPx": round(chamfer_drawing, 3),
        "chamferModelPx": round(chamfer_model, 3),
        "chamferDrawingPct": round(chamfer_drawing / diagonal * 100, 3) if diagonal else None,
        "sizePx": [int(w), int(h)],
    }, overlay_path


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: drawing_compare.py <json-config>")
    cfg = json.loads(sys.argv[1])
    step = cfg.get("step")
    drawing_png = cfg.get("drawingPng")
    out_dir = cfg.get("outputDir")
    direction_name = cfg.get("direction") or "front"
    direction = cfg.get("projectionDir") or DIRECTIONS.get(direction_name) or DIRECTIONS["front"]
    if not step or not os.path.isfile(step):
        raise SystemExit("STEP 文件不存在：" + str(step))
    if not drawing_png or not os.path.isfile(drawing_png):
        raise SystemExit("图纸视图 PNG 不存在：" + str(drawing_png))
    os.makedirs(out_dir, exist_ok=True)
    model_crop, drawing_crop, model_png, info = load_masks(step, drawing_png, direction, out_dir)
    import numpy as np
    import cv2
    draw_h, draw_w = drawing_crop.shape
    best = None
    # 正交投影相对图纸可能旋转 90/180/270 度
    for rotation in (0, 90, 180, 270):
        rotated = np.rot90(model_crop, k=rotation // 90)
        scaled = cv2.resize(rotated, (draw_w, draw_h), interpolation=cv2.INTER_NEAREST)
        metrics, overlay_path = compare_masks(scaled, drawing_crop, out_dir)
        metrics["rotation"] = rotation
        if best is None or metrics["iou"] > best[0]["iou"]:
            best = (metrics, overlay_path)
    metrics, overlay_path = best
    payload = {
        "ok": True,
        "step": step,
        "drawingPng": drawing_png,
        "direction": direction_name,
        "projectionDir": list(direction),
        "outputDir": out_dir,
        "modelPng": model_png,
        "overlayPng": overlay_path,
        "metrics": {**info, **metrics},
    }
    with open(os.path.join(out_dir, "compare.json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
    print(MARKER + json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(MARKER + json.dumps({"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=2)}, ensure_ascii=False))
        sys.exit(1)
