"""
AutoMate 子集接入：校验装配 JSON 的 occurrences / mates 契约。

AutoMate（CC0）原始数据是 ``assemblies.zip``（每个装配一个 JSON）、
``step.zip`` / ``parasolid.zip``（按零件 id）与 parquet 元数据，共约 35 GB。
本适配器只消费**已解压的装配 JSON 目录**（小样本，几 MB），校验：

- ``assemblyId`` 唯一、``parts`` / ``occurrences`` 非空；
- occurrence 的 ``transform`` 是 16 个有限数；
- mate 的 ``mateType`` 属于已知枚举（FASTENED / PLANAR / REVOLUTE /
CYLINDRICAL / SLIDER / PARALLEL / BALL / PIN_SLOT），occurrence 索引在范围内，
``mcfs`` 为两个 4×4 矩阵（16 个有限数）。

本地装配目录缺失时输出 ``skipped=true``（verify-bench 记为 SKIP）；不需要下载
35 GB 全量包。CI 用 ``--self-test`` 的合成装配覆盖上述规则。

命令行：

python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/dataset_automate.py plugins/fabbox/fabbox-cadquery/benchmark/datasets/automate/manifest.json
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/dataset_automate.py --self-test

stdout 末行：``FABBOX_DATASET_RESULT {json}``
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile

MARKER = "FABBOX_DATASET_RESULT "
SCHEMA = "fabbox-dataset-metrics/v1"
MATE_TYPES = ("FASTENED", "PLANAR", "REVOLUTE", "CYLINDRICAL",
              "SLIDER", "PARALLEL", "BALL", "PIN_SLOT")


def is_matrix16(value):
    return (isinstance(value, list) and len(value) == 16
            and all(isinstance(item, (int, float)) and not isinstance(item, bool)
                    and math.isfinite(float(item)) for item in value))


def validate_assembly(doc, allowed, require_mcf):
    issues = []
    if not isinstance(doc, dict):
        return ["装配 JSON 不是对象"], set()
    assembly_id = str(doc.get("assemblyId") or "").strip()
    if not assembly_id:
        issues.append("缺少 assemblyId")
    parts = doc.get("parts")
    occurrences = doc.get("occurrences")
    if not isinstance(parts, list) or not parts:
        issues.append("parts 为空")
    if not isinstance(occurrences, list) or not occurrences:
        issues.append("occurrences 为空")
        occurrences = []
    for index, occurrence in enumerate(occurrences):
        if not isinstance(occurrence, dict):
            issues.append("occurrences[%d] 不是对象" % index)
            continue
        transform = occurrence.get("transform")
        if transform is not None and not is_matrix16(transform):
            issues.append("occurrences[%d].transform 不是 16 个有限数" % index)
        for key in ("fixed", "hidden"):
            if key in occurrence and not isinstance(occurrence.get(key), bool):
                issues.append("occurrences[%d].%s 不是布尔值" % (index, key))
    mates = doc.get("mates")
    mate_types = set()
    if mates is not None and not isinstance(mates, list):
        issues.append("mates 不是数组")
        mates = []
    for index, mate in enumerate(mates or []):
        if not isinstance(mate, dict):
            issues.append("mates[%d] 不是对象" % index)
            continue
        mate_type = str(mate.get("mateType") or "")
        mate_types.add(mate_type)
        if mate_type not in allowed:
            issues.append("mates[%d].mateType 未知：%r" % (index, mate_type))
        pair = mate.get("occurrences")
        if not isinstance(pair, list) or len(pair) != 2:
            issues.append("mates[%d].occurrences 必须是两个索引" % index)
        else:
            for slot, value in enumerate(pair):
                if not isinstance(value, int) or isinstance(value, bool) \
                        or value < 0 or value >= len(occurrences):
                    issues.append("mates[%d].occurrences[%d]=%r 越界（共 %d 个 occurrence）"
                                  % (index, slot, value, len(occurrences)))
        for key in ("has_step", "has_parasolid"):
            if key in mate and not isinstance(mate.get(key), bool):
                issues.append("mates[%d].%s 不是布尔值" % (index, key))
        if require_mcf:
            mcfs = mate.get("mcfs")
            if not isinstance(mcfs, list) or len(mcfs) != 2 or not all(is_matrix16(item) for item in mcfs):
                issues.append("mates[%d].mcfs 必须是两个 16 元素矩阵" % index)
    return issues, mate_types


def payloadValue(dataset_id, results, failures, mate_types, skipped=False, reason=""):
    return {
        "schema": SCHEMA,
        "datasetId": dataset_id,
        "ok": not failures,
        "skipped": skipped,
        "reason": reason,
        "models": len(results),
        "featureClasses": sorted(mate_types),
        "failures": failures,
        "results": results,
    }


def run_manifest(manifest_path):
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    config = manifest.get("dataset") or {}
    dataset_id = str(manifest.get("datasetId") or "automate")
    assemblies_dir = str(config.get("assembliesDir") or "")
    if assemblies_dir and not os.path.isabs(assemblies_dir):
        assemblies_dir = os.path.join(os.path.dirname(manifest_path), assemblies_dir)
    if not assemblies_dir or not os.path.isdir(assemblies_dir):
        return payloadValue(dataset_id, [], [], set(), skipped=True,
                        reason="本地装配子集尚未解压：%s" % (assemblies_dir or "<未配置 assembliesDir>"))
    allowed = set(str(item) for item in (config.get("allowedMateTypes") or MATE_TYPES))
    require_mcf = bool(config.get("requireMcf", True))
    limit = int(config.get("maxAssemblies") or 20)
    names = sorted(name for name in os.listdir(assemblies_dir) if name.lower().endswith(".json"))[:limit]
    results, failures, mate_types, seen = [], [], set(), set()
    for name in names:
        path = os.path.join(assemblies_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except Exception as exc:
            failures.append({"id": name, "ok": False, "issues": ["JSON 读取失败：%s" % str(exc)[:160]]})
            continue
        issues, types = validate_assembly(doc, allowed, require_mcf)
        mate_types.update(types)
        assembly_id = str((doc or {}).get("assemblyId") or name)
        if assembly_id in seen:
            issues.append("assemblyId 重复")
        seen.add(assembly_id)
        entry = {"id": assembly_id, "file": name, "ok": not issues,
                 "occurrences": len((doc or {}).get("occurrences") or []),
                 "mates": len((doc or {}).get("mates") or []),
                 "mateTypes": sorted(types)}
        if issues:
            entry["issues"] = issues
            failures.append(entry)
        results.append(entry)
    return payloadValue(dataset_id, results, failures, mate_types)


def assembly(assembly_id, mate_type="REVOLUTE", bad_index=False, short_mcfs=False):
    matrix = [1.0, 0.0, 0.0, 0.0,
              0.0, 1.0, 0.0, 0.0,
              0.0, 0.0, 1.0, 0.0,
              0.0, 0.0, 0.0, 1.0]
    return {
        "assemblyId": assembly_id,
        "parts": [{"id": "p1", "name": "shaft"}, {"id": "p2", "name": "housing"}],
        "occurrences": [
            {"transform": matrix, "fixed": True, "hidden": False},
            {"transform": matrix, "fixed": False, "hidden": False},
        ],
        "mates": [{
            "name": "mate-1",
            "id": "m1",
            "mateType": mate_type,
            "occurrences": [0, 99 if bad_index else 1],
            "mcfs": [matrix[:15] if short_mcfs else matrix, matrix],
            "has_step": True,
            "has_parasolid": True,
        }],
    }


def self_test():
    allowed = set(MATE_TYPES)
    checks = []
    issues, types = validate_assembly(assembly("asm-good"), allowed, True)
    checks.append({"name": "accepts valid assembly", "ok": not issues,
                   "detail": "；".join(issues)[:200]})
    checks.append({"name": "collects mate types", "ok": types == {"REVOLUTE"}, "detail": str(sorted(types))})
    bad_issues, _ = validate_assembly(assembly("asm-bad", mate_type="WELD",
                                                 bad_index=True, short_mcfs=True), allowed, True)
    checks.append({
        "name": "rejects unknown mateType / out-of-range occurrence / short mcfs",
        "ok": any("mateType" in issue for issue in bad_issues)
              and any("越界" in issue for issue in bad_issues)
              and any("mcfs" in issue for issue in bad_issues),
        "detail": "；".join(bad_issues)[:240],
    })
    with tempfile.TemporaryDirectory(prefix="automate-selftest-") as tmp:
        assemblies_dir = os.path.join(tmp, "assemblies")
        os.makedirs(assemblies_dir)
        for assembly_id, mate_type in (("asm-1", "FASTENED"), ("asm-2", "PIN_SLOT")):
            with open(os.path.join(assemblies_dir, assembly_id + ".json"), "w", encoding="utf-8") as handle:
                json.dump(assembly(assembly_id, mate_type=mate_type), handle)
        manifest_path = os.path.join(tmp, "manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump({"datasetId": "automate",
                       "dataset": {"assembliesDir": "assemblies", "maxAssemblies": 2}}, handle)
        report = run_manifest(manifest_path)
        checks.append({"name": "manifest directory scan",
                       "ok": report["models"] == 2 and report["ok"]
                             and report["featureClasses"] == ["FASTENED", "PIN_SLOT"],
                       "detail": json.dumps(report, ensure_ascii=False)[:240]})
    failed = [item for item in checks if not item["ok"]]
    return {
        "schema": SCHEMA,
        "datasetId": "automate",
        "mode": "self-test",
        "ok": not failed,
        "skipped": False,
        "models": 2,
        "featureClasses": sorted(allowed),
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
        payload = {"schema": SCHEMA, "datasetId": "automate", "ok": False,
                   "skipped": False, "models": 0, "featureClasses": [],
                   "failures": [{"id": "<adapter>", "ok": False, "issues": [str(exc)[:300]]}],
                   "results": []}
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
