"""
坏例基准集：用注入缺陷的 DXF 度量几何清理层的收益。

每个用例现场生成一个“带病”图纸（不把二进制样例放进仓库），跑一遍
``dxf_clean.clean_dxf``，再从写出的文件回读验证缺陷是否真的消失：

- duplicate-lines：同一段线画 4 遍，重复应只剩 1 条；
- gap-corners：矩形四角各留 0.02mm 缝，四角坐标应重合；
- zero-length：混入零长度线，应被删除且不误删正常线；
- unit-inch：$INSUNITS=inch 的 10×10 方框，应缩放到 254mm 并把单位写回 mm；
- clean-passthrough：本来就干净，不产生任何改动。

命令行：

python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/badcases.py                     # 生成到 build/badcases/
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/badcases.py --dir /tmp/badcases  # 换生成目录

stdout 末行：``FABBOX_BADCASES_RESULT {json}``，有用例失败时退出码非 0
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLUGIN_DIR = os.path.join(ROOT, "plugins", "native", "fabbox-cadquery", "host")
OUT_DIR = os.path.join(ROOT, "build", "badcases")
MARKER = "FABBOX_BADCASES_RESULT "
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

from dxf_clean import clean_dxf  # noqa: E402  (需要先插入插件目录)


def new_doc(units=4):
    import ezdxf

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = units
    return doc, doc.modelspace()


def write(doc, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    doc.saveas(path)
    return path


def bbox(doc):
    xs, ys = [], []
    for entity in doc.modelspace():
        if entity.dxftype() == "LINE":
            xs.extend([entity.dxf.start.x, entity.dxf.end.x])
            ys.extend([entity.dxf.start.y, entity.dxf.end.y])
        elif entity.dxftype() == "LWPOLYLINE":
            for x, y in entity.get_points("xy"):
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return [round(max(xs) - min(xs), 3), round(max(ys) - min(ys), 3)]


# 用例：建造缺陷 -> 清理 -> 回读验收

def case_duplicate_lines(workdir):
    doc, msp = new_doc()
    for _ in range(4):
        msp.add_line((0, 0), (100, 0))
    msp.add_line((0, 0), (0, 60))
    path = write(doc, os.path.join(workdir, "duplicate-lines.dxf"))

    payload = clean_dxf(path, os.path.join(workdir, "duplicate-lines-clean.dxf"))
    import ezdxf

    cleaned = ezdxf.readfile(payload["output"])
    lines = [entity for entity in cleaned.modelspace() if entity.dxftype() == "LINE"]
    failures = []
    if payload["removed"]["duplicates"] != 3:
        failures.append("重复删除 %d 条，期望 3" % payload["removed"]["duplicates"])
    if len(lines) != 2:
        failures.append("清理后剩 %d 条线，期望 2" % len(lines))
    return {
        "defectsBefore": 4,
        "defectsAfter": max(0, len(lines) - 1),
        "payload": payload,
        "failures": failures,
    }


def case_gap_corners(workdir):
    gap = 0.02
    doc, msp = new_doc()
    corners = [(0, 0), (90, 0), (90, 60), (0, 60)]
    for index, (x, y) in enumerate(corners):
        nx, ny = corners[(index + 1) % 4]
        msp.add_line((x, y), (nx, ny))
    # 每条线终点故意缩短 gap：形成 4 个开口
    for entity in msp:
        start = entity.dxf.start
        end = entity.dxf.end
        length = ((end.x - start.x) ** 2 + (end.y - start.y) ** 2) ** 0.5
        ratio = (length - gap) / length
        entity.dxf.end = (start.x + (end.x - start.x) * ratio,
                          start.y + (end.y - start.y) * ratio,
                          0)
    path = write(doc, os.path.join(workdir, "gap-corners.dxf"))

    # 默认容差（0.01）先负责“报出”缺陷，放大到 0.05 才真正合并
    detect_only = clean_dxf(path, os.path.join(workdir, "gap-corners-detect.dxf"))
    payload = clean_dxf(path, os.path.join(workdir, "gap-corners-clean.dxf"), tolerance_mm=0.05)
    import ezdxf

    cleaned = ezdxf.readfile(payload["output"])
    endpoints = []
    for entity in cleaned.modelspace():
        if entity.dxftype() == "LINE":
            endpoints.append((entity.dxf.start.x, entity.dxf.start.y))
            endpoints.append((entity.dxf.end.x, entity.dxf.end.y))
    failures = []
    if detect_only["snapped"]["nearMissPairs"] < 4:
        failures.append("默认容差未报出近似端点对：%d" % detect_only["snapped"]["nearMissPairs"])
    if payload["snapped"]["clusters"] < 4:
        failures.append("吸附簇 %d 个，期望 ≥4" % payload["snapped"]["clusters"])
    # 吸附是把一簇端点挪到簇心：验收“每角只剩一个位置”，位置偏移不超过半个间隙
    distinct = {(round(px, 6), round(py, 6)) for px, py in endpoints}
    if len(distinct) != 4:
        failures.append("清理后端点位置 %d 个，期望 4（四角各一个）" % len(distinct))
    for x, y in corners:
        nearest = min(((px - x) ** 2 + (py - y) ** 2) ** 0.5 for px, py in endpoints)
        if nearest > gap:
            failures.append("角点 (%s,%s) 偏移 %.4f，超过半个间隙 %.3f" % (x, y, nearest, gap))
            break
    if payload["snapped"]["maxMovedMm"] > gap:
        failures.append("最大吸附位移 %.4f 超过半个间隙" % payload["snapped"]["maxMovedMm"])
    if payload["snapped"]["openEndsBefore"] != 8:
        failures.append("清理前开口端点 %s 个，期望 8" % payload["snapped"]["openEndsBefore"])
    if payload["snapped"]["openEnds"] != 0:
        failures.append("清理后仍有 %s 个开口端点" % payload["snapped"]["openEnds"])
    return {
        "defectsBefore": 4,
        "defectsAfter": 0 if not failures else 1,
        "payload": payload,
        "detected": detect_only["snapped"]["nearMissPairs"],
        "failures": failures,
    }


def case_zero_length(workdir):
    doc, msp = new_doc()
    msp.add_line((0, 0), (100, 0))
    msp.add_line((50, 10), (50, 10))
    path = write(doc, os.path.join(workdir, "zero-length.dxf"))

    payload = clean_dxf(path, os.path.join(workdir, "zero-length-clean.dxf"))
    failures = []
    if payload["removed"]["degenerate"] != 1:
        failures.append("退化删除 %d 个，期望 1" % payload["removed"]["degenerate"])
    if payload["after"]["entities"] != 1:
        failures.append("清理后 %d 个实体，期望 1" % payload["after"]["entities"])
    return {"defectsBefore": 1, "defectsAfter": 0 if not failures else 1, "payload": payload, "failures": failures}


def case_unit_inch(workdir):
    doc, msp = new_doc(units=1)
    for start, end in (((0, 0), (10, 0)), ((10, 0), (10, 6)), ((10, 6), (0, 6)), ((0, 6), (0, 0))):
        msp.add_line(start, end)
    path = write(doc, os.path.join(workdir, "unit-inch.dxf"))

    payload = clean_dxf(path, os.path.join(workdir, "unit-inch-clean.dxf"), scale_to_mm=True)
    import ezdxf

    cleaned = ezdxf.readfile(payload["output"])
    size = bbox(cleaned)
    failures = []
    if payload["units"]["name"] != "inch" or not payload["units"]["applied"]:
        failures.append("单位识别/缩放未生效：%s" % payload["units"])
    if size is None or abs(size[0] - 254) > 1 or abs(size[1] - 152.4) > 1:
        failures.append("缩放后尺寸 %s，期望 254×152.4" % size)
    if int(cleaned.header.get("$INSUNITS", 0)) != 4:
        failures.append("单位未写回 mm：%s" % cleaned.header.get("$INSUNITS"))
    return {"defectsBefore": 1, "defectsAfter": 0 if not failures else 1, "payload": payload, "failures": failures}


def case_clean_passthrough(workdir):
    doc, msp = new_doc()
    for start, end in (((0, 0), (80, 0)), ((80, 0), (80, 40)), ((80, 40), (0, 40)), ((0, 40), (0, 0))):
        msp.add_line(start, end)
    path = write(doc, os.path.join(workdir, "clean.dxf"))

    payload = clean_dxf(path, os.path.join(workdir, "clean-clean.dxf"))
    failures = []
    if payload["removed"]["duplicates"] or payload["removed"]["degenerate"]:
        failures.append("干净件被误删：%s" % payload["removed"])
    if payload["snapped"]["moved"] != 0:
        failures.append("干净件被误吸附 %d 个端点" % payload["snapped"]["moved"])
    if payload["after"]["entities"] != 4:
        failures.append("实体数从 4 变成 %d" % payload["after"]["entities"])
    return {"defectsBefore": 0, "defectsAfter": 0, "payload": payload, "failures": failures}


def case_extract_clean(workdir):
    """
    清理接到提取之前：带病图纸进入提取器时，缺陷已在入口被去掉
    """
    doc, msp = new_doc()
    edges = [((0, 0), (120, 0)), ((120, 0), (120, 80)), ((120, 80), (0, 80)), ((0, 80), (0, 0))]
    for (x0, y0), (x1, y1) in edges:
        dx, dy = x1 - x0, y1 - y0
        length = (dx * dx + dy * dy) ** 0.5
        ratio = (length - 0.02) / length
        msp.add_line((x0, y0), (x0 + dx * ratio, y0 + dy * ratio))
    msp.add_line((0, 0), (120, 0))
    msp.add_line((60, 40), (60, 40))
    path = write(doc, os.path.join(workdir, "dirty-plate.dxf"))

    import drawing_dxf

    raw = drawing_dxf.extract(path, workdir, render_preview=False, clean=False)
    cleaned = drawing_dxf.extract(path, workdir, render_preview=False, clean=True, tolerance_mm=0.05)
    cleanup = cleaned.get("cleanup") or {}
    failures = []
    if raw.get("cleanup") is not None:
        failures.append("clean=false 仍返回了清理结果")
    if cleanup.get("removed", {}).get("duplicates") != 1:
        failures.append("重复线删除 %s 条，期望 1" % cleanup.get("removed", {}).get("duplicates"))
    if cleanup.get("removed", {}).get("degenerate") != 1:
        failures.append("退化实体删除 %s 个，期望 1" % cleanup.get("removed", {}).get("degenerate"))
    if cleanup.get("snapped", {}).get("moved", 0) < 8:
        failures.append("吸附端点 %s 个，期望 ≥8" % cleanup.get("snapped", {}).get("moved"))
    # 6 个实体（4 边 + 1 重复 + 1 零长度），清掉重复和退化后应剩 4
    if cleanup.get("after", {}).get("entities") != 4:
        failures.append("清理后实体 %s 个，期望 4" % cleanup.get("after", {}).get("entities"))
    if not any("几何清理" in item for item in cleaned.get("warnings") or []):
        failures.append("提取结果没有清理摘要")
    return {
        "defectsBefore": 3,
        "defectsAfter": 0 if not failures else 1,
        "payload": cleanup,
        "failures": failures,
    }


def case_profile_closure(workdir):
    """
    轮廓必须由闭合环生成：带缝图纸 clean=false 报不闭合并降级，clean=true 回到闭环轮廓
    """
    gap = 0.02
    doc, msp = new_doc()
    # 轴对齐矩形：同时覆盖“无标题栏时不能把外形当图框排除”
    corners = [(0, 0), (120, 0), (120, 80), (0, 80)]
    for index, (x, y) in enumerate(corners):
        nx, ny = corners[(index + 1) % 4]
        dx, dy = nx - x, ny - y
        length = (dx * dx + dy * dy) ** 0.5
        ratio = (length - gap) / length
        msp.add_line((x, y), (x + dx * ratio, y + dy * ratio))
    # 内部闭合矩形（孔/型腔）：只有内环闭合时，不能被当成外轮廓
    hole = (((30, 25), (50, 25)), ((50, 25), (50, 37)), ((50, 37), (30, 37)), ((30, 37), (30, 25)))
    for start, end in hole:
        msp.add_line(start, end)
    path = write(doc, os.path.join(workdir, "profile-closure.dxf"))

    import drawing_dxf

    raw = drawing_dxf.extract(path, workdir, render_preview=False, clean=False)
    cleaned = drawing_dxf.extract(path, workdir, render_preview=False, clean=True, tolerance_mm=0.05)
    raw_view = (raw.get("views") or [{}])[0]
    cleaned_view = (cleaned.get("views") or [{}])[0]
    failures = []
    if raw_view.get("profileClosed") is not False:
        failures.append("clean=false 仍报闭合：%s" % raw_view.get("profileClosed"))
    if "degraded" not in str(raw_view.get("profileSource")):
        failures.append("clean=false 轮廓来源未标记降级：%s" % raw_view.get("profileSource"))
    if int(raw_view.get("openEnds") or 0) < 8:
        failures.append("clean=false 开口端点 %s 个，期望 ≥8" % raw_view.get("openEnds"))
    if not any("轮廓未闭合" in item for item in raw.get("warnings") or []):
        failures.append("clean=false 没有轮廓未闭合警告")
    # 栅格兜底也不能被画布边界裁掉：降级轮廓应接近 120×80 的真实外形
    degraded = raw_view.get("profilePointsMm") or []
    degraded_area = 0.0
    for index in range(len(degraded)):
        x1, y1 = degraded[index]
        x2, y2 = degraded[(index + 1) % len(degraded)]
        degraded_area += x1 * y2 - x2 * y1
    degraded_area = abs(degraded_area) / 2
    if degraded_area < 120 * 80 * 0.9:
        failures.append("降级轮廓面积 %.1f 过小，栅格画布疑似裁边" % degraded_area)
    if cleaned_view.get("profileClosed") is not True:
        failures.append("clean=true 仍未闭合：%s" % cleaned_view.get("profileClosed"))
    if cleaned_view.get("profileSource") != "closed-loop":
        failures.append("clean=true 轮廓来源 %s，期望 closed-loop" % cleaned_view.get("profileSource"))
    if len(cleaned_view.get("profilePointsMm") or []) != 4:
        failures.append("clean=true 外轮廓 %d 点，期望 4（矩形四角）" % len(cleaned_view.get("profilePointsMm") or []))
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {"raw": raw_view, "cleaned": cleaned_view},
        "failures": failures,
    }


def case_circle_profile(workdir):
    """
    原生圆参与闭合：纯圆法兰不能因为“没有线段”降级成畸形轮廓
    """
    doc, msp = new_doc()
    msp.add_circle((0, 0), 40)
    for center in ((15, 0), (-10, 10), (0, -12)):
        msp.add_circle(center, 5)
    path = write(doc, os.path.join(workdir, "circle-flange.dxf"))

    import drawing_dxf

    payload = drawing_dxf.extract(path, workdir, render_preview=False)
    view = (payload.get("views") or [{}])[0]
    failures = []
    if payload.get("circleCount") != 4:
        failures.append("原生圆 %s 个，期望 4" % payload.get("circleCount"))
    if view.get("profileClosed") is not True or view.get("profileSource") != "closed-loop":
        failures.append("圆法兰轮廓未按闭环生成：%s / closed=%s" % (view.get("profileSource"), view.get("profileClosed")))
    if len(view.get("profilePointsMm") or []) < 24:
        failures.append("圆轮廓 %d 点，期望 ≥24" % len(view.get("profilePointsMm") or []))
    if len(view.get("holes") or []) < 3:
        failures.append("圆孔 %d 个，期望 ≥3" % len(view.get("holes") or []))
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {
            "circleCount": payload.get("circleCount"),
            "view": {key: view.get(key) for key in ("profileSource", "profileClosed", "openEnds", "holes")},
        },
        "failures": failures,
    }


def case_centerline_profile(workdir):
    """
    中心线伸出零件轮廓时，闭环轮廓不能被判死；外圆也不能被当成孔
    """
    doc, msp = new_doc()
    msp.add_circle((0, 0), 40)
    for start, end in (((-50, 0), (-30, 0)), ((30, 0), (50, 0)), ((0, -50), (0, -30)), ((0, 30), (0, 50))):
        msp.add_line(start, end)
    path = write(doc, os.path.join(workdir, "centerline-boss.dxf"))

    import drawing_dxf

    payload = drawing_dxf.extract(path, workdir, render_preview=False)
    view = (payload.get("views") or [{}])[0]
    profile = view.get("profilePointsMm") or []
    area = 0.0
    for index in range(len(profile)):
        x1, y1 = profile[index]
        x2, y2 = profile[(index + 1) % len(profile)]
        area += x1 * y2 - x2 * y1
    area = abs(area) / 2
    failures = []
    if view.get("profileClosed") is not True or view.get("profileSource") != "closed-loop":
        failures.append("中心线伸出时轮廓被判降级：%s / closed=%s" % (view.get("profileSource"), view.get("profileClosed")))
    if len(profile) < 24:
        failures.append("圆轮廓 %d 点，期望 ≥24" % len(profile))
    if not 4800 <= area <= 5100:
        failures.append("圆轮廓面积 %.1f，期望约 5026（π×40²）" % area)
    if view.get("holes"):
        failures.append("外圆被当成孔：%d 个" % len(view.get("holes")))
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {"profileSource": view.get("profileSource"), "profileClosed": view.get("profileClosed"), "areaMm2": round(area, 1), "holes": len(view.get("holes") or [])},
        "failures": failures,
    }


def case_closure_primitives(workdir):
    """
    闭合环构建的单元级覆盖：T 型接头、重复边、自相交、容差、圆环
    """
    import drawing_dxf

    failures = []
    rect = [((0, 0), (100, 0)), ((100, 0), (100, 60)), ((100, 60), (0, 60)), ((0, 60), (0, 0))]

    # T 型接头：矩形 + 从底边伸出的短线，闭环仍应唯一
    loops = drawing_dxf.closed_loops_from_edges(rect + [((50, 0), (50, -20))], 0.01)
    if len(loops) != 1 or abs(loops[0]["area"] - 6000) > 1:
        failures.append("T 型接头闭环 %d 个 / 面积 %s" % (
            len(loops), round(loops[0]["area"], 3) if loops else "-"))

    # 重复边：同一矩形画两遍，仍只应有一个闭环
    loops = drawing_dxf.closed_loops_from_edges(rect + rect, 0.01)
    if len(loops) != 1:
        failures.append("重复边闭环 %d 个，期望 1" % len(loops))

    # 0.02 缝：默认容差 0.01 不闭合，0.05 才闭合
    gapped = []
    for (x0, y0), (x1, y1) in rect:
        length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        ratio = (length - 0.02) / length
        gapped.append(((x0, y0), (x0 + (x1 - x0) * ratio, y0 + (y1 - y0) * ratio)))
    if drawing_dxf.closed_loops_from_edges(gapped, 0.01):
        failures.append("0.02 缝在 0.01 容差下被误判闭合")
    if len(drawing_dxf.closed_loops_from_edges(gapped, 0.05)) != 1:
        failures.append("0.02 缝在 0.05 容差下未闭合")

    # 自相交（蝴蝶结）：在交点切分后应恢复成两个三角形环，总面积 3000
    bowtie = [((0, 0), (100, 60)), ((100, 60), (100, 0)), ((100, 0), (0, 60)), ((0, 60), (0, 0))]
    loops = drawing_dxf.closed_loops_from_edges(bowtie, 0.01)
    if len(loops) != 2 or abs(sum(loop["area"] for loop in loops) - 3000) > 1:
        failures.append("自交切分得到 %d 个环 / 面积 %.1f，期望 2 个 / 3000" % (
            len(loops), sum(loop["area"] for loop in loops)))

    # 端点过冲：四条线互相穿过，切分后应恢复 100×60 的闭环
    overshoot = [((-5, 0), (105, 0)), ((-5, 60), (105, 60)),
                 ((0, -5), (0, 65)), ((100, -5), (100, 65))]
    loops = drawing_dxf.closed_loops_from_edges(overshoot, 0.01)
    if len(loops) != 1 or abs(loops[0]["area"] - 6000) > 1:
        failures.append("过冲线框恢复 %d 个环 / 面积 %s，期望 1 个 / 6000" % (
            len(loops), round(loops[0]["area"], 1) if loops else "-"))

    # 开口端点与最大缺口
    ends, gap = drawing_dxf.open_end_stats(gapped, 0.01)
    if ends != 8 or abs(gap - 0.02) > 1e-6:
        failures.append("开口统计 %d 个 / 缺口 %.4f，期望 8 / 0.02" % (ends, gap))

    # 圆环
    loop = drawing_dxf.circle_loop({"xUnit": 0, "yUnit": 0, "radiusUnit": 20}, 1.0)
    circle_area = 0.0
    for index in range(len(loop["points"])):
        x1, y1 = loop["points"][index]
        x2, y2 = loop["points"][(index + 1) % len(loop["points"])]
        circle_area += x1 * y2 - x2 * y1
    circle_area = abs(circle_area) / 2
    if not 1230 <= circle_area <= 1270:
        failures.append("圆环面积 %.1f，期望约 1256" % circle_area)

    return {
        "defectsBefore": 0,
        "defectsAfter": 0 if not failures else 1,
        "payload": {"circleAreaMm2": round(circle_area, 1)},
        "failures": failures,
    }


def case_bulge_polyline(workdir):
    """
    LWPOLYLINE bulge 展开：两段半圆应得到圆轮廓，而不是两条弦
    """
    doc, msp = new_doc()
    msp.add_lwpolyline([(0, 0, 1.0), (40, 0, 1.0)], format="xyb", close=True)
    path = write(doc, os.path.join(workdir, "bulge-circle.dxf"))

    import drawing_dxf

    payload = drawing_dxf.extract(path, workdir, render_preview=False)
    view = (payload.get("views") or [{}])[0]
    profile = view.get("profilePointsMm") or []
    area = 0.0
    for index in range(len(profile)):
        x1, y1 = profile[index]
        x2, y2 = profile[(index + 1) % len(profile)]
        area += x1 * y2 - x2 * y1
    area = abs(area) / 2
    failures = []
    if view.get("profileClosed") is not True:
        failures.append("bulge 圆未闭合：%s" % view.get("profileSource"))
    if len(profile) < 12:
        failures.append("bulge 圆轮廓 %d 点，期望 ≥12" % len(profile))
    if not 1200 <= area <= 1300:
        failures.append("bulge 圆面积 %.1f，期望约 1256" % area)
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {"profileSource": view.get("profileSource"), "areaMm2": round(area, 1)},
        "failures": failures,
    }


def case_dwg_plate(workdir):
    """
    DWG 入口：转换通过质量门禁时才校验轮廓，否则跳过（不伪装成功）
    """
    source = os.path.join(ROOT, "plugins", "builtin", "fabbox-cad-convert", "samples", "sample-plate.dwg")
    if not os.path.isfile(source):
        return {"skipped": "缺少 sample-plate.dwg", "defectsBefore": None, "defectsAfter": None, "payload": {}, "failures": []}

    import drawing_dxf

    try:
        payload = drawing_dxf.extract(source, workdir, render_preview=False)
    except Exception as exc:
        message = str(exc)
        if "DWG" in message or "转换" in message:
            return {"skipped": "DWG 转换不可用：" + message[:120], "defectsBefore": None, "defectsAfter": None, "payload": {}, "failures": []}
        raise
    view = (payload.get("views") or [{}])[0]
    failures = []
    if payload.get("viewCount", 0) < 1:
        failures.append("DWG 未产出视图")
    if not view.get("profilePointsMm"):
        failures.append("DWG 视图没有轮廓点")
    if view.get("profileClosed") is not True:
        failures.append("DWG 轮廓未闭合：%s" % view.get("profileSource"))
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {"viewCount": payload.get("viewCount"), "profileSource": view.get("profileSource"), "circles": payload.get("circleCount")},
        "failures": failures,
    }


def case_overshoot_profile(workdir):
    """
    端点过冲：自交切分后应恢复闭环轮廓，而不是降级成栅格外形
    """
    doc, msp = new_doc()
    for start, end in (((-5, 0), (105, 0)), ((-5, 60), (105, 60)),
                       ((0, -5), (0, 65)), ((100, -5), (100, 65))):
        msp.add_line(start, end)
    path = write(doc, os.path.join(workdir, "overshoot.dxf"))

    import drawing_dxf

    payload = drawing_dxf.extract(path, workdir, render_preview=False)
    view = (payload.get("views") or [{}])[0]
    profile = view.get("profilePointsMm") or []
    area = 0.0
    for index in range(len(profile)):
        x1, y1 = profile[index]
        x2, y2 = profile[(index + 1) % len(profile)]
        area += x1 * y2 - x2 * y1
    area = abs(area) / 2
    failures = []
    if view.get("profileClosed") is not True or view.get("profileSource") != "closed-loop":
        failures.append("过冲线框未恢复闭环：%s / closed=%s" % (view.get("profileSource"), view.get("profileClosed")))
    if len(profile) != 4:
        failures.append("恢复轮廓 %d 点，期望 4（矩形四角）" % len(profile))
    if not 5900 <= area <= 6100:
        failures.append("恢复轮廓面积 %.1f，期望 6000" % area)
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {"profileSource": view.get("profileSource"), "areaMm2": round(area, 1)},
        "failures": failures,
    }


def case_hatch_section(workdir):
    """
    HATCH 语义：实体填充面域进入 hatchRegions，并把视图判为剖面
    """
    doc, msp = new_doc()
    for start, end in (((0, 0), (100, 0)), ((100, 0), (100, 60)), ((100, 60), (0, 60)), ((0, 60), (0, 0))):
        msp.add_line(start, end)
    hatch = msp.add_hatch(color=2)
    # 填充带贴住左边框：剖面空腔是简单多边形，可直接作为 pocket
    hatch.paths.add_polyline_path([(0, 30), (90, 30), (90, 35), (0, 35)], is_closed=True)
    path = write(doc, os.path.join(workdir, "hatch-section.dxf"))

    import drawing_dxf

    payload = drawing_dxf.extract(path, workdir, render_preview=False)
    view = (payload.get("views") or [{}])[0]
    regions = view.get("hatchRegions") or []
    failures = []
    if payload.get("hatchCount") != 1:
        failures.append("HATCH 计数 %s，期望 1" % payload.get("hatchCount"))
    if view.get("viewKind") != "section":
        failures.append("HATCH 视图未判为剖面：%s" % view.get("viewKind"))
    if view.get("profileClosed") is not True:
        failures.append("HATCH 影响了外轮廓闭合：%s" % view.get("profileSource"))
    if not regions:
        failures.append("没有 hatchRegions")
    else:
        region = regions[0]
        if not 445 <= float(region.get("areaMm2") or 0) <= 455:
            failures.append("HATCH 面积 %s，期望 450" % region.get("areaMm2"))
        if not 4.70 <= float(region.get("meanWidthMm") or 0) <= 4.78:
            failures.append("HATCH 平均厚度 %s，期望约 4.737" % region.get("meanWidthMm"))
    hatch_model = view.get("hatchModel") or {}
    if len(hatch_model.get("materialProfileMm") or []) < 3:
        failures.append("hatchModel 没有材料轮廓")
    if not 440 <= float(hatch_model.get("materialAreaMm2") or 0) <= 460:
        failures.append("hatchModel 材料面积 %s，期望约 450" % hatch_model.get("materialAreaMm2"))
    if not hatch_model.get("voidRegionsMm"):
        failures.append("hatchModel 没有空腔候选")
    elif not 5400 <= float(hatch_model["voidRegionsMm"][0].get("areaMm2") or 0) <= 5700:
        failures.append("空腔面积 %s，期望约 5550" % hatch_model["voidRegionsMm"][0].get("areaMm2"))

    profile_script = os.path.join(PLUGIN_DIR, "drawing_profile.py")
    views_json = os.path.splitext(path)[0] + ".json"
    material = None
    for mode in ("outer", "material"):
        run = subprocess.run(
            [sys.executable, profile_script, json.dumps({
                "viewsJson": views_json,
                "outputDir": workdir,
                "hatchMode": mode,
            }, ensure_ascii=False)],
            capture_output=True, text=True,
        )
        line = next((item for item in reversed(run.stdout.splitlines()) if item.startswith("FABBOX_PROFILE_RESULT ")), "")
        if not line:
            failures.append("hatchMode=%s 没有返回结果：%s" % (mode, (run.stderr or run.stdout)[:160]))
            continue
        payload = json.loads(line[len("FABBOX_PROFILE_RESULT "):])
        if mode == "outer" and payload.get("profileUsed") != "outer":
            failures.append("默认模式 profileUsed=%s，期望 outer" % payload.get("profileUsed"))
        if mode == "material":
            material = payload
    if material is not None:
        if material.get("profileUsed") != "hatch-material":
            failures.append("material 模式 profileUsed=%s" % material.get("profileUsed"))
        if not 440 <= float(material.get("areaMm2") or 0) <= 460:
            failures.append("material 模式面积 %s，期望约 450" % material.get("areaMm2"))
        if not material.get("pockets"):
            failures.append("material 模式没有空腔 pocket")
    return {
        "defectsBefore": 1,
        "defectsAfter": 0 if not failures else 1,
        "payload": {
            "viewKind": view.get("viewKind"),
            "hatchAreaMm2": view.get("hatchAreaMm2"),
            "regions": len(regions),
            "coveragePct": hatch_model.get("coveragePct"),
            "profileUsed": (material or {}).get("profileUsed"),
            "materialAreaMm2": (material or {}).get("areaMm2"),
            "pockets": (material or {}).get("pockets"),
        },
        "failures": failures,
    }


CASES = [
    ("dxf-duplicate-lines", case_duplicate_lines, "geometry"),
    ("dxf-gap-corners", case_gap_corners, "topology"),
    ("dxf-zero-length", case_zero_length, "geometry"),
    ("dxf-unit-inch", case_unit_inch, "compat"),
    ("dxf-clean-passthrough", case_clean_passthrough, "regression"),
    ("dxf-extract-clean", case_extract_clean, "integration"),
    ("dxf-profile-closure", case_profile_closure, "profile"),
    ("dxf-circle-profile", case_circle_profile, "profile"),
    ("dxf-centerline-profile", case_centerline_profile, "profile"),
    ("dxf-closure-primitives", case_closure_primitives, "unit"),
    ("dxf-bulge-polyline", case_bulge_polyline, "bulge"),
    ("dxf-dwg-plate", case_dwg_plate, "integration"),
    ("dxf-overshoot-profile", case_overshoot_profile, "profile"),
    ("dxf-hatch-section", case_hatch_section, "hatch"),
]


def main(argv=None):
    parser = argparse.ArgumentParser(description="DXF 清理坏例基准集")
    parser.add_argument("--dir", type=str, default=OUT_DIR, help="生成目录")
    args = parser.parse_args(argv)
    os.makedirs(args.dir, exist_ok=True)

    results = []
    failed = 0
    skipped = 0
    for case_id, builder, category in CASES:
        try:
            result = builder(args.dir)
            failures = result["failures"]
        except Exception as exc:  # 单个用例异常不影响其它用例
            result = {"defectsBefore": None, "defectsAfter": None, "payload": {}}
            failures = ["用例异常：%s" % str(exc)[:200]]
        skip_reason = result.get("skipped")
        if skip_reason:
            status = "SKIP"
            skipped += 1
        else:
            status = "PASS" if not failures else "FAIL"
        if failures:
            failed += 1
        results.append({
            "id": case_id,
            "category": category,
            "status": status,
            "defectsBefore": result.get("defectsBefore"),
            "defectsAfter": result.get("defectsAfter"),
            "skipped": skip_reason,
            "issues": failures,
        })
        if skip_reason:
            print("[badcase] %-24s %-4s %s" % (case_id, status, skip_reason))
        else:
            print("[badcase] %-24s %-4s 缺陷 %s → %s %s" % (
                case_id, status, result.get("defectsBefore"), result.get("defectsAfter"),
                "" if not failures else "| " + "；".join(failures)))

    payload = {
        "schema": "fabbox-badcases/v1",
        "cases": len(results),
        "passed": len(results) - failed - skipped,
        "failed": failed,
        "skipped": skipped,
        "results": results,
    }
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
