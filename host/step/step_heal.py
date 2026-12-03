"""
STEP 几何清理层（Shape Healing）。

把导入的 STEP 修到可以安全参与特征识别、装配和再导出：

* **容差清理**：``ShapeFix_Shape`` 按给定 precision 修壳/面/线框——缝合同域小间隙、
修正退化边与自交，这是“两个件粘在一起”“布尔后碎面”最常见的来源。
* **同域合并**：``ShapeUpgrade_UnifySameDomain`` 把共面/共圆柱的相邻面并成一个，
消除转换和布尔留下的碎面（特征识别里的假台阶、假通道多半是碎面造成的）。
* **合法性与体积闸门**：修复前后各跑一次 ``BRepCheck_Analyzer`` 和体积；
修完不合法、实体数变少或体积漂移超过 1%，直接退回原始形状，绝不把更差的
几何交给下游。
* **单位**：OCCT 读取 STEP 时已按文件单位换算到 mm，这里回读包围盒做量纲自检。

CLI::

python3 step_heal.py '{"path":"<step>","outputPath":"<step>","toleranceMm":0.001}'

stdout 末行：``FABBOX_STEP_HEAL_RESULT {json}``
"""
from __future__ import annotations

import json
import os
import sys

MARKER = "FABBOX_STEP_HEAL_RESULT "
SCHEMA = "fabbox-step-heal/v1"
DEFAULT_TOLERANCE_MM = 0.001
MAX_VOLUME_DELTA_PCT = 1.0


def read_shape(step_path):
    import cadquery as cq

    return cq.importers.importStep(step_path).val().wrapped


def measure_shape(shape):
    """
    面/壳/实体数、包围盒、体积、自由边与合法性
    """
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.Bnd import Bnd_Box
    from OCP.GProp import GProp_GProps
    from OCP.ShapeAnalysis import ShapeAnalysis_FreeBounds
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID
    from OCP.TopExp import TopExp
    from OCP.TopTools import TopTools_IndexedMapOfShape

    def count(kind):
        index_map = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(shape, kind, index_map)
        return index_map.Extent()

    def count_edges(compound):
        if compound is None:
            return 0
        index_map = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(compound, TopAbs_EDGE, index_map)
        return index_map.Extent()

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    box = Bnd_Box()
    BRepBndLib.Add_s(shape, box)
    bbox = [round(value, 4) for value in box.Get()] if not box.IsVoid() else None
    free = ShapeAnalysis_FreeBounds(shape)
    return {
        "faces": count(TopAbs_FACE),
        "shells": count(TopAbs_SHELL),
        "solids": count(TopAbs_SOLID),
        "freeEdges": count_edges(free.GetOpenWires()) + count_edges(free.GetClosedWires()),
        "volumeMm3": round(props.Mass(), 3),
        "bboxMinMax": bbox,
        "valid": bool(BRepCheck_Analyzer(shape).IsValid()),
    }


def heal_shape(shape, tolerance_mm=DEFAULT_TOLERANCE_MM):
    """
    返回 {"shape": 清理后形状|原形状, "stats": {...}}。失败时退回原形状
    """
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.ShapeFix import ShapeFix_Shape
    from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain

    before = measure_shape(shape)
    warnings = []
    tolerance = max(float(tolerance_mm or DEFAULT_TOLERANCE_MM), 1e-6)

    fixed = shape
    try:
        fixer = ShapeFix_Shape(shape)
        fixer.SetPrecision(tolerance)
        fixer.SetMaxTolerance(max(tolerance * 100.0, 0.1))
        fixer.Perform()
        fixed = fixer.Shape()
    except Exception as exc:
        warnings.append("ShapeFix 失败：%s" % str(exc)[:160])

    merged = fixed
    try:
        unify = ShapeUpgrade_UnifySameDomain(fixed, True, True, False)
        unify.Build()
        merged = unify.Shape()
    except Exception as exc:
        warnings.append("同域合并失败：%s" % str(exc)[:160])

    after = measure_shape(merged)
    delta = after["volumeMm3"] - before["volumeMm3"]
    delta_pct = (abs(delta) / before["volumeMm3"] * 100.0) if before["volumeMm3"] else 0.0

    accepted = True
    if not BRepCheck_Analyzer(merged).IsValid():
        accepted = False
        warnings.append("清理后几何不合法，已退回原始形状。")
    elif after["solids"] < before["solids"]:
        accepted = False
        warnings.append("清理后实体数从 %d 变成 %d，已退回原始形状。"
                        % (before["solids"], after["solids"]))
    elif delta_pct > MAX_VOLUME_DELTA_PCT:
        accepted = False
        warnings.append("清理后体积漂移 %.2f%%（阈值 %.1f%%），已退回原始形状。"
                        % (delta_pct, MAX_VOLUME_DELTA_PCT))

    if after["freeEdges"] > 0:
        warnings.append("模型有 %d 条自由边（开口壳），不是闭合实体，体积/布尔结果不可信。"
                        % after["freeEdges"])

    return {
        "shape": merged if accepted else shape,
        "stats": {
            "toleranceMm": round(tolerance, 6),
            "before": before,
            "after": after,
            "facesMerged": before["faces"] - after["faces"],
            "volumeDeltaMm3": round(delta, 3),
            "volumeDeltaPct": round(delta_pct, 4),
            "accepted": accepted,
            "warnings": warnings,
        },
    }


def write_step(shape, step_path):
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    os.makedirs(os.path.dirname(os.path.abspath(step_path)), exist_ok=True)
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    status = writer.Write(step_path)
    if status.name != "IFSelect_RetDone":
        raise RuntimeError("STEP 写出失败：%s" % status)


def heal_step(step_path, output_path="", tolerance_mm=DEFAULT_TOLERANCE_MM):
    try:
        shape = read_shape(step_path)
    except ImportError:
        return {"ok": False, "error": "未找到 CADQuery/OCP。请安装：python3 -m pip install cadquery"}
    except Exception as exc:
        return {"ok": False, "error": "STEP 导入失败：%s" % str(exc)[:240]}

    result = heal_shape(shape, tolerance_mm)
    stats = result["stats"]
    written = ""
    if output_path:
        try:
            write_step(result["shape"], output_path)
            written = os.path.abspath(output_path)
        except Exception as exc:
            return {"ok": False, "error": "STEP 写出失败：%s" % str(exc)[:240], "stats": stats}

    return {
        "ok": True,
        "schema": SCHEMA,
        "file": os.path.abspath(step_path),
        "output": written,
        "stats": stats,
    }


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(MARKER + json.dumps({"ok": False, "error": "缺少参数：{\"path\":\"<step>\"}"},
                                  ensure_ascii=False))
        return 2
    try:
        request = json.loads(argv[0])
    except ValueError as exc:
        print(MARKER + json.dumps({"ok": False, "error": "参数不是合法 JSON：%s" % exc},
                                  ensure_ascii=False))
        return 2

    step_path = str(request.get("path") or "").strip()
    if step_path == "" or not os.path.isfile(step_path):
        print(MARKER + json.dumps({"ok": False, "error": "STEP 文件不存在：" + step_path},
                                  ensure_ascii=False))
        return 2
    tolerance = request.get("toleranceMm", DEFAULT_TOLERANCE_MM)
    payload = heal_step(step_path, str(request.get("outputPath") or "").strip(), tolerance)
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
