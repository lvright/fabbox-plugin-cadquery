"""
CADENA-Bench 子集接入：校验 HF parquet / 本地导出的零件网格。

CADENA-Bench（MIT）是单张 HF parquet 表（约 6.4 GB，3,396 行），每行是
``part_id / family / mesh(STL 字节) / prompt / ref``，**没有 STEP，也没有
bbox/volume 标注**。因此本适配器只做“数据契约 + 网格可信度”校验，不伪装
几何精度对比：

- 必需列齐全、part_id 唯一、family 属于六个族；
- ``mesh`` 能被解析为 STL（二进制/ASCII），三角面数、包围盒有限且非退化；
- ``prompt`` / ``ref``（参考 CAD 程序）非空。

本地数据缺失（子集未下载）时输出 ``skipped=true``，由 verify-bench 记为 SKIP。
CI 不需要下载数据集：``--self-test`` 用合成 fixture 覆盖上述规则。

命令行：

python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/dataset_cadena.py plugins/fabbox/fabbox-cadquery/benchmark/datasets/cadena/manifest.json
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/dataset_cadena.py --self-test

stdout 末行：``FABBOX_DATASET_RESULT {json}``
"""
from __future__ import annotations

import base64
import json
import math
import os
import struct
import sys
import tempfile

MARKER = "FABBOX_DATASET_RESULT "
SCHEMA = "fabbox-dataset-metrics/v1"
CADENA_FAMILIES = (
    "shafts_and_bushings",
    "gears_and_bearings",
    "housings_and_frames",
    "levers_and_profiles",
    "springs_and_fasteners",
    "tooling_and_gauges",
)


def mesh_bytes(row):
    raw = row.get("mesh")
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw)
    encoded = row.get("meshBase64") or (raw if isinstance(raw, str) and raw else None)
    if encoded:
        try:
            return base64.b64decode(str(encoded), validate=True)
        except Exception:
            return None
    return None


def stl_metrics(data):
    """
    返回 {triangles, bboxMm}；二进制不匹配时回退 ASCII STL
    """
    if len(data) >= 84:
        count = struct.unpack("<I", data[80:84])[0]
        if 84 + 50 * count == len(data) and count > 0:
            low = [float("inf")] * 3
            high = [float("-inf")] * 3
            for index in range(count):
                offset = 84 + 50 * index + 12
                for vertex in range(3):
                    values = struct.unpack_from("<3f", data, offset + 12 * vertex)
                    if not all(math.isfinite(value) for value in values):
                        raise ValueError("mesh 顶点含非有限值")
                    for axis in range(3):
                        low[axis] = min(low[axis], values[axis])
                        high[axis] = max(high[axis], values[axis])
            return {"triangles": count,
                    "bboxMm": [round(high[axis] - low[axis], 3) for axis in range(3)]}
    text = data.decode("utf-8", errors="replace")
    if "vertex" not in text:
        raise ValueError("mesh 既不是二进制 STL 也不是 ASCII STL")
    low = [float("inf")] * 3
    high = [float("-inf")] * 3
    vertices = 0
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 4 and parts[0] == "vertex":
            values = [float(parts[1]), float(parts[2]), float(parts[3])]
            if not all(math.isfinite(value) for value in values):
                raise ValueError("mesh 顶点含非有限值")
            for axis in range(3):
                low[axis] = min(low[axis], values[axis])
                high[axis] = max(high[axis], values[axis])
            vertices += 1
    if vertices == 0:
        raise ValueError("ASCII STL 没有 vertex")
    return {"triangles": vertices // 3,
            "bboxMm": [round(high[axis] - low[axis], 3) for axis in range(3)]}


def read_rows(path, limit):
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".parquet":
        import pyarrow.parquet as parquet
        reader = parquet.ParquetFile(path)
        rows = []
        for batch in reader.iter_batches(batch_size=max(limit, 1)):
            rows.extend(batch.to_pylist())
            if len(rows) >= limit:
                break
        return rows[:limit]
    if suffix in (".jsonl", ".ndjson", ".json"):
        rows = []
        if suffix == ".json":
            with open(path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
            rows = doc if isinstance(doc, list) else (doc.get("rows") or [])
            return rows[:limit]
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                rows.append(json.loads(line))
                if len(rows) >= limit:
                    break
        return rows
    raise RuntimeError("不支持的数据格式：%s（支持 .parquet / .jsonl / .json）" % suffix)


def table_columns(path):
    if os.path.splitext(path)[1].lower() != ".parquet":
        return None
    import pyarrow.parquet as parquet
    return list(parquet.ParquetFile(path).schema_arrow.names)


def validateValue(rows, config):
    required = list(config.get("requiredColumns") or ["part_id", "family", "mesh", "prompt", "ref"])
    allowed = [str(item) for item in (config.get("families") or CADENA_FAMILIES)]
    min_triangles = int(config.get("meshMinTriangles") or 4)
    max_bbox = float(config.get("maxBboxMm") or 5000.0)
    results, failures, families, seen = [], [], set(), set()
    for index, row in enumerate(rows):
        row = row if isinstance(row, dict) else {}
        issues = []
        missing = [key for key in required if row.get(key) in (None, "")]
        if missing:
            issues.append("缺列/空值：%s" % ", ".join(missing))
        part_id = str(row.get("part_id") or "").strip() or "row-%d" % index
        if part_id in seen:
            issues.append("part_id 重复")
        seen.add(part_id)
        family = str(row.get("family") or "")
        if family:
            families.add(family)
        if family not in allowed:
            issues.append("family 不在 %d 个已知族内：%r" % (len(allowed), family))
        for key in ("prompt", "ref"):
            if not str(row.get(key) or "").strip():
                issues.append("%s 为空" % key)
        mesh = mesh_bytes(row)
        metrics = {}
        if mesh is None:
            issues.append("mesh 缺失或无法 base64 解码")
        else:
            try:
                metrics = stl_metrics(mesh)
                if metrics["triangles"] < min_triangles:
                    issues.append("三角面 %d < %d" % (metrics["triangles"], min_triangles))
                if any(value <= 0 or value > max_bbox for value in metrics["bboxMm"]):
                    issues.append("包围盒退化或超限：%s mm" % metrics["bboxMm"])
            except Exception as exc:
                issues.append(str(exc)[:160])
        entry = {"id": part_id, "family": family, "ok": not issues,
                 "triangles": metrics.get("triangles"), "bboxMm": metrics.get("bboxMm")}
        if issues:
            entry["issues"] = issues
            failures.append(entry)
        results.append(entry)
    return {"results": results, "failures": failures, "families": sorted(families)}


def payloadValue(dataset_id, validation, skipped=False, reason=""):
    return {
        "schema": SCHEMA,
        "datasetId": dataset_id,
        "ok": not validation["failures"],
        "skipped": skipped,
        "reason": reason,
        "models": len(validation["results"]),
        "featureClasses": validation["families"],
        "failures": validation["failures"],
        "results": validation["results"],
    }


def run_manifest(manifest_path):
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    config = manifest.get("dataset") or {}
    dataset_id = str(manifest.get("datasetId") or "cadena-bench")
    data_path = str(config.get("dataPath") or "")
    if data_path and not os.path.isabs(data_path):
        data_path = os.path.join(os.path.dirname(manifest_path), data_path)
    if not data_path or not os.path.isfile(data_path):
        return payloadValue(dataset_id, {"results": [], "failures": [], "families": []},
                        skipped=True, reason="本地子集尚未下载：%s" % (data_path or "<未配置 dataPath>"))
    columns = table_columns(data_path)
    if columns is not None:
        missing = [key for key in (config.get("requiredColumns") or [])
                   if key not in columns]
        if missing:
            return payloadValue(dataset_id, {"results": [], "families": [],
                                         "failures": [{"id": "<schema>", "ok": False,
                                                       "issues": ["parquet 缺少列：%s" % ", ".join(missing)]}]})
    rows = read_rows(data_path, int(config.get("maxRows") or 200))
    return payloadValue(dataset_id, validateValue(rows, config))


def tetra_stl():
    """
    自测用最小闭合网格：四面体 4 个三角面
    """
    vertices = [(0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (0.0, 10.0, 0.0), (0.0, 0.0, 10.0)]
    faces = [(0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2)]
    chunks = [b"\0" * 80, struct.pack("<I", len(faces))]
    for face in faces:
        a, b, c = (vertices[index] for index in face)
        chunks.append(struct.pack("<12fH", 0.0, 0.0, 0.0, *a, *b, *c, 0))
    return b"".join(chunks)


def self_test():
    checks = []
    config = {"requiredColumns": ["part_id", "family", "mesh", "prompt", "ref"],
              "families": list(CADENA_FAMILIES), "meshMinTriangles": 4, "maxBboxMm": 5000}
    mesh = base64.b64encode(tetra_stl()).decode("ascii")
    good = [{"part_id": "cadena-1", "family": "levers_and_profiles", "mesh": mesh,
             "prompt": "L 形杠杆", "ref": "cq.Workplane('XY').polyline(...)"},
            {"part_id": "cadena-2", "family": "shafts_and_bushings", "mesh": mesh,
             "prompt": "阶梯轴", "ref": "cq.Workplane('XY').circle(5).extrude(40)"}]
    with tempfile.TemporaryDirectory(prefix="cadena-selftest-") as tmp:
        good_path = os.path.join(tmp, "good.jsonl")
        with open(good_path, "w", encoding="utf-8") as handle:
            for row in good:
                handle.write(json.dumps(row) + "\n")
        report = validateValue(read_rows(good_path, 10), config)
        checks.append({"name": "accepts valid rows",
                       "ok": not report["failures"] and len(report["results"]) == 2,
                       "detail": json.dumps(report["failures"])[:200]})
        checks.append({"name": "reports families",
                       "ok": report["families"] == ["levers_and_profiles", "shafts_and_bushings"],
                       "detail": str(report["families"])})
        bad = [dict(good[0], part_id="dup", family="not_a_family"),
               dict(good[1], part_id="dup", mesh="not-base64")]
        bad_path = os.path.join(tmp, "bad.jsonl")
        with open(bad_path, "w", encoding="utf-8") as handle:
            for row in bad:
                handle.write(json.dumps(row) + "\n")
        report = validateValue(read_rows(bad_path, 10), config)
        checks.append({"name": "rejects unknown family / duplicate id / bad mesh",
                       "ok": len(report["failures"]) == 2
                             and any("family" in issue for issue in report["failures"][0]["issues"])
                             and any("part_id 重复" in issue for issue in report["failures"][1]["issues"]),
                       "detail": json.dumps(report["failures"], ensure_ascii=False)[:240]})
    failed = [item for item in checks if not item["ok"]]
    return {
        "schema": SCHEMA,
        "datasetId": "cadena-bench",
        "mode": "self-test",
        "ok": not failed,
        "skipped": False,
        "models": 2,
        "featureClasses": list(CADENA_FAMILIES),
        "failures": [],
        "results": checks,
    }


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if "--self-test" in argv:
            payload = self_test()
        else:
            if not argv:
                raise RuntimeError("缺少 manifest 路径（或使用 --self-test）")
            payload = run_manifest(os.path.abspath(argv[0]))
    except Exception as exc:
        payload = {"schema": SCHEMA, "datasetId": "cadena-bench", "ok": False,
                   "skipped": False, "models": 0, "featureClasses": [],
                   "failures": [{"id": "<adapter>", "ok": False, "issues": [str(exc)[:300]]}],
                   "results": []}
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
