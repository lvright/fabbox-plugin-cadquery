"""
DXF 几何清理层：端点吸附、重复实体合并、退化实体删除、单位归一。

对应 DWG/DXF → 3D 流水线里“粘连/错位/比例不对”的上游根因：

* **端点吸附**：把容差内的端点/多段线顶点聚成一簇，统一挪到簇心，消除
“看着闭合、实际断开 0.02mm”的线框——这是后面拉伸/闭合判定失败的头号原因。
* **重复实体合并**：同一对端点画了两遍的线、同圆心同半径的圆/弧，只留一个。
* **退化实体删除**：零长度线、零半径圆、点数不足的多段线。
* **单位归一**：读 ``$INSUNITS``；显式 ``scaleToMm`` 时按比例缩放模型空间并写回
mm。判定不出单位（0=unitless）只提醒，不乱猜。

CLI::

python3 dxf_clean.py '{"path":"<dxf>","outputPath":"<dxf>","toleranceMm":0.01,"scaleToMm":false}'

stdout 末行：``FABBOX_DXF_CLEAN_RESULT {json}``
"""
from __future__ import annotations

import json
import os
import sys

MARKER = "FABBOX_DXF_CLEAN_RESULT "
SCHEMA = "fabbox-dxf-clean/v1"
DEFAULT_TOLERANCE_MM = 0.01

# $INSUNITS -> (名称, 换算到 mm 的比例)
INSUNITS = {
    0: ("unitless", None),
    1: ("inch", 25.4),
    2: ("foot", 304.8),
    4: ("mm", 1.0),
    5: ("cm", 10.0),
    6: ("m", 1000.0),
}


def import_ezdxf():
    import ezdxf

    return ezdxf


def line_length(entity):
    start, end = entity.dxf.start, entity.dxf.end
    return ((end.x - start.x) ** 2 + (end.y - start.y) ** 2 + (end.z - start.z) ** 2) ** 0.5


def dedupe_key(entity, cell):
    kind = entity.dxftype()
    if kind == "LINE":
        start, end = entity.dxf.start, entity.dxf.end
        first = (round(start.x / cell), round(start.y / cell), round(start.z / cell))
        second = (round(end.x / cell), round(end.y / cell), round(end.z / cell))
        return ("LINE",) + tuple(sorted((first, second)))
    if kind in ("CIRCLE", "ARC"):
        center, radius = entity.dxf.center, entity.dxf.radius
        return (kind,
                round(center.x / cell), round(center.y / cell), round(center.z / cell), round(radius / cell))
    return (kind, entity.dxf.handle)


def entity_points(entity):
    """
    返回 [(kind, 引用)]，引用用于回写坐标
    """
    kind = entity.dxftype()
    if kind == "LINE":
        return [("start", None), ("end", None)]
    if kind == "LWPOLYLINE":
        return [("vertex", index) for index in range(len(entity))]
    return []


def get_point(entity, kind, index):
    if entity.dxftype() == "LINE":
        return entity.dxf.start if kind == "start" else entity.dxf.end
    return entity.get_points("xy")[index]


def set_point(entity, kind, index, x, y):
    if entity.dxftype() == "LINE":
        from ezdxf.math import Vec3

        z = entity.dxf.start.z if kind == "start" else entity.dxf.end.z
        if kind == "start":
            entity.dxf.start = Vec3(x, y, z)
        else:
            entity.dxf.end = Vec3(x, y, z)
        return
    points = entity.get_points("xyb")
    points[index] = (x, y, points[index][2])
    entity.set_points(points, format="xyb")


def snap_endpoints(entities, tolerance):
    """
    端点/顶点按容差聚类，统一挪到簇心。返回统计
    """
    points = []           # 每项为 (entity, kind, index, x, y)
    for entity in entities:
        for kind, index in entity_points(entity):
            point = get_point(entity, kind, index)
            points.append((entity, kind, index, float(point[0]), float(point[1])))
    if not points:
        return {"endpoints": 0, "clusters": 0, "moved": 0}

    parent = list(range(len(points)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    cell = max(tolerance, 1e-9)
    grid = {}
    for index, (_, _, _, x, y) in enumerate(points):
        gx, gy = int(round(x / cell)), int(round(y / cell))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in grid.get((gx + dx, gy + dy), []):
                    ox, oy = points[other][3], points[other][4]
                    if ((x - ox) ** 2 + (y - oy) ** 2) ** 0.5 <= tolerance:
                        root_a, root_b = find(index), find(other)
                        if root_a != root_b:
                            parent[root_b] = root_a
        grid.setdefault((gx, gy), []).append(index)

    groups = {}
    for index in range(len(points)):
        groups.setdefault(find(index), []).append(index)

    clusters = 0
    moved = 0
    max_moved = 0.0
    for members in groups.values():
        if len(members) < 2:
            continue
        clusters += 1
        cx = sum(points[index][3] for index in members) / len(members)
        cy = sum(points[index][4] for index in members) / len(members)
        for index in members:
            entity, kind, vertex, x, y = points[index]
            if abs(x - cx) <= 1e-12 and abs(y - cy) <= 1e-12:
                continue
            set_point(entity, kind, vertex, cx, cy)
            moved += 1
            max_moved = max(max_moved, ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5)

    # 没合上但“差一点”的端点对：告诉调用方该把容差调到多大
    near_cell = max(tolerance * 10.0, tolerance)
    near_grid = {}
    near_pairs = 0
    near_max = 0.0
    for index, (_, _, _, x, y) in enumerate(points):
        gx, gy = int(round(x / near_cell)), int(round(y / near_cell))
        for dx in (0, 1, -1):
            for dy in (0, 1, -1):
                for other in near_grid.get((gx + dx, gy + dy), []):
                    ox, oy = points[other][3], points[other][4]
                    distance = ((x - ox) ** 2 + (y - oy) ** 2) ** 0.5
                    if tolerance < distance <= near_cell:
                        near_pairs += 1
                        near_max = max(near_max, distance)
        near_grid.setdefault((gx, gy), []).append(index)

    return {
        "endpoints": len(points),
        "clusters": clusters,
        "moved": moved,
        "maxMovedMm": round(max_moved, 4),
        "nearMissPairs": near_pairs,
        "maxNearMissMm": round(near_max, 4),
    }


def count_open_ends(entities, tolerance):
    """
    统计容差内没有邻居的端点 = 线框开口数（闭合件为 0）
    """
    points = []
    for entity in entities:
        for kind, index in entity_points(entity):
            point = get_point(entity, kind, index)
            points.append((float(point[0]), float(point[1])))
    if not points:
        return 0

    cell = max(tolerance, 1e-9)
    grid = {}
    for index, (x, y) in enumerate(points):
        grid.setdefault((int(round(x / cell)), int(round(y / cell))), []).append(index)

    open_ends = 0
    for index, (x, y) in enumerate(points):
        gx, gy = int(round(x / cell)), int(round(y / cell))
        joined = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in grid.get((gx + dx, gy + dy), []):
                    if other == index:
                        continue
                    ox, oy = points[other]
                    if ((x - ox) ** 2 + (y - oy) ** 2) ** 0.5 <= tolerance:
                        joined = True
                        break
                if joined:
                    break
            if joined:
                break
        if not joined:
            open_ends += 1
    return open_ends


def clean_doc(doc, tolerance_mm=DEFAULT_TOLERANCE_MM, scale_to_mm=False):
    """
    在已加载的 DXF 解析库 文档上就地清理，返回统计（不读写文件）
    """
    msp = doc.modelspace()
    tolerance = max(float(tolerance_mm or DEFAULT_TOLERANCE_MM), 1e-6)
    warnings = []
    # 开口端点按“精确重合”判定：这样清理前后的数字可比
    open_before = count_open_ends(list(msp), 1e-6)

    insunits = int(doc.header.get("$INSUNITS", 0) or 0)
    unit_name, scale_to_mm_ratio = INSUNITS.get(insunits, ("unknown", None))
    if scale_to_mm_ratio is None:
        warnings.append("图纸未声明单位（$INSUNITS=%d），尺寸按当前数值处理，请确认是 mm。" % insunits)

    has_insert = any(entity.dxftype() == "INSERT" for entity in msp)
    scaled = False
    if scale_to_mm and scale_to_mm_ratio and abs(scale_to_mm_ratio - 1.0) > 1e-9:
        if has_insert:
            warnings.append("含块参照（INSERT），为避免块内容比例错乱，本次未做单位缩放。")
        else:
            from ezdxf.math import Matrix44

            matrix = Matrix44.scale(scale_to_mm_ratio)
            for entity in list(msp):
                entity.transform(matrix)
            doc.header["$INSUNITS"] = 4
            scaled = True
            warnings.append("已按 $INSUNITS=%s 缩放 ×%s 到 mm。" % (unit_name, scale_to_mm_ratio))

    entities = list(msp)
    before = len(entities)

    removed_degenerate = 0
    for entity in list(entities):
        kind = entity.dxftype()
        degenerate = False
        if kind == "LINE" and line_length(entity) <= tolerance:
            degenerate = True
        elif kind in ("CIRCLE", "ARC") and float(entity.dxf.radius) <= tolerance:
            degenerate = True
        elif kind == "LWPOLYLINE" and len(entity) < 2:
            degenerate = True
        if degenerate:
            msp.delete_entity(entity)
            removed_degenerate += 1

    cell = max(tolerance, 1e-9)
    seen = set()
    removed_duplicates = 0
    for entity in list(msp):
        key = dedupe_key(entity, cell)
        if key in seen:
            msp.delete_entity(entity)
            removed_duplicates += 1
        else:
            seen.add(key)

    snapped = snap_endpoints(list(msp), tolerance)
    snapped["openEndsBefore"] = open_before
    snapped["openEnds"] = count_open_ends(list(msp), 1e-6)
    after = len(list(msp))

    return {
        "toleranceMm": round(tolerance, 6),
        "units": {
            "insunits": insunits,
            "name": unit_name,
            "scaleToMm": scale_to_mm_ratio,
            "applied": scaled,
        },
        "before": {"entities": before},
        "after": {"entities": after},
        "removed": {"duplicates": removed_duplicates, "degenerate": removed_degenerate},
        "snapped": snapped,
        "warnings": warnings,
    }


def clean_dxf(dxf_path, output_path="", tolerance_mm=DEFAULT_TOLERANCE_MM, scale_to_mm=False):
    try:
        ezdxf = import_ezdxf()
    except ImportError:
        return {"ok": False, "error": "未找到 ezdxf。请安装：python3 -m pip install ezdxf"}

    try:
        doc = ezdxf.readfile(dxf_path)
    except Exception as exc:
        return {"ok": False, "error": "DXF 读取失败：%s" % str(exc)[:240]}

    stats = clean_doc(doc, tolerance_mm, scale_to_mm)

    written = ""
    if output_path:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            doc.saveas(output_path)
            written = os.path.abspath(output_path)
        except Exception as exc:
            return {"ok": False, "error": "DXF 写出失败：%s" % str(exc)[:240]}

    return {"ok": True, "schema": SCHEMA, "file": os.path.abspath(dxf_path),
            "output": written, **stats}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(MARKER + json.dumps({"ok": False, "error": "缺少参数：{\"path\":\"<dxf>\"}"},
                                  ensure_ascii=False))
        return 2
    try:
        request = json.loads(argv[0])
    except ValueError as exc:
        print(MARKER + json.dumps({"ok": False, "error": "参数不是合法 JSON：%s" % exc},
                                  ensure_ascii=False))
        return 2

    dxf_path = str(request.get("path") or "").strip()
    if dxf_path == "" or not os.path.isfile(dxf_path):
        print(MARKER + json.dumps({"ok": False, "error": "DXF 文件不存在：" + dxf_path},
                                  ensure_ascii=False))
        return 2
    payload = clean_dxf(
        dxf_path,
        str(request.get("outputPath") or "").strip(),
        request.get("toleranceMm", DEFAULT_TOLERANCE_MM),
        request.get("scaleToMm", False) is True,
    )
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
