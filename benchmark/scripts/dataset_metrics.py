"""
开源数据集子集的几何回归：导入 STEP 并比对 manifest 中的期望指标。

由 ``npm run verify:bench`` 的 ``kind=dataset`` 用例调用，不单独作为产品入口。
manifest 格式见 ``plugins/fabbox/fabbox-cadquery/benchmark/datasets/<id>/manifest.json``：
每个模型声明 ``bboxMm`` / ``volumeMm3`` / ``faces`` / ``solids``，
本脚本用 CadQuery/OCCT 重新导入后逐项比对，任一超差即返回非零退出码。

stdout 末行：``FABBOX_DATASET_RESULT {json}``
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import sys
import tempfile

MARKER = "FABBOX_DATASET_RESULT "


def materialize(step_path):
    """
    支持 .step 与 .step.gz：压缩包解到临时文件，返回 (可读路径, 待清理路径)
    """
    if not str(step_path).lower().endswith(".gz"):
        return step_path, None
    handle = tempfile.NamedTemporaryFile(suffix=".step", delete=False)
    handle.close()
    with gzip.open(step_path, "rb") as source, open(handle.name, "wb") as target:
        shutil.copyfileobj(source, target)
    return handle.name, handle.name


def shape_metrics(step_path):
    import cadquery as cq
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    shape = cq.importers.importStep(step_path).val()
    solids = shape.Solids()
    if not solids:
        raise RuntimeError("STEP 没有实体")
    mins = [None, None, None]
    maxs = [None, None, None]
    volume = 0.0
    for solid in solids:
        box = solid.BoundingBox()
        volume += float(solid.Volume())
        for index, (low, high) in enumerate(((box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax))):
            mins[index] = low if mins[index] is None else min(mins[index], low)
            maxs[index] = high if maxs[index] is None else max(maxs[index], high)
    faces = 0
    explorer = TopExp_Explorer(shape.wrapped, TopAbs_FACE)
    while explorer.More():
        faces += 1
        explorer.Next()
    solid_count = 0
    explorer = TopExp_Explorer(shape.wrapped, TopAbs_SOLID)
    while explorer.More():
        solid_count += 1
        explorer.Next()
    return {
        "bboxMm": [round(maxs[i] - mins[i], 3) for i in range(3)],
        "volumeMm3": round(volume, 3),
        "faces": faces,
        "solids": solid_count,
    }


def compare(expected, actual, tolerance):
    issues = []
    bbox_tol = float(tolerance.get("bboxMm") or 0.01)
    volume_tol = float(tolerance.get("volumePct") or 0.1) / 100.0
    for index, value in enumerate(expected.get("bboxMm") or []):
        actual_value = (actual.get("bboxMm") or [])[index]
        if abs(float(actual_value) - float(value)) > bbox_tol:
            issues.append("bbox[%d] %s vs %s" % (index, actual_value, value))
    expected_volume = float(expected.get("volumeMm3") or 0.0)
    if expected_volume > 0:
        if abs(float(actual["volumeMm3"]) - expected_volume) / expected_volume > volume_tol:
            issues.append("volume %s vs %s" % (actual["volumeMm3"], expected_volume))
    for key in ("faces", "solids"):
        if expected.get(key) is not None and int(actual[key]) != int(expected[key]):
            issues.append("%s %s vs %s" % (key, actual[key], expected[key]))
    return issues


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(MARKER + json.dumps({"ok": False, "error": "缺少 manifest 路径"}, ensure_ascii=False))
        return 2
    manifest_path = os.path.abspath(argv[0])
    if not os.path.isfile(manifest_path):
        print(MARKER + json.dumps({"ok": False, "error": "manifest 不存在：" + manifest_path}, ensure_ascii=False))
        return 2
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    base = os.path.dirname(manifest_path)
    tolerance = manifest.get("tolerance") or {}
    results = []
    failures = []
    feature_classes = set()
    for model in manifest.get("models") or []:
        model_id = str(model.get("id") or model.get("file"))
        step_path = os.path.join(base, str(model.get("file") or ""))
        feature_types = model.get("featureTypes")
        temp_path = None
        try:
            readable, temp_path = materialize(step_path)
            actual = shape_metrics(readable)
            issues = compare(model, actual, tolerance)
        except Exception as exc:  # 单个模型失败不中断其余模型
            actual = {}
            issues = [str(exc)[:240]]
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        if not isinstance(feature_types, list) or not feature_types:
            issues.append("缺少 featureTypes 标注")
        else:
            feature_classes.update(str(item) for item in feature_types)
        row = {"id": model_id, "ok": not issues, "actual": actual,
               "featureTypes": feature_types if isinstance(feature_types, list) else []}
        if issues:
            row["issues"] = issues
            failures.append(row)
            print("[dataset] FAIL %s: %s" % (model_id, "；".join(issues)), file=sys.stderr)
        else:
            print("[dataset] PASS %s %s mm3" % (model_id, actual.get("volumeMm3")), file=sys.stderr)
        results.append(row)
    payload = {
        "schema": "fabbox-dataset-metrics/v1",
        "datasetId": manifest.get("datasetId"),
        "ok": not failures,
        "models": len(results),
        "featureClasses": sorted(feature_classes),
        "failures": failures,
        "results": results,
    }
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
