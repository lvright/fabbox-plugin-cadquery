"""
MFCAD++ STEP 特征评测与参数先验（dev-only）。

数据来源：``plugins/fabbox/fabbox-cadquery/benchmark/datasets/mfcadpp/raw/MFCAD++_dataset/step/<split>/*.step``
（本地子集，gitignored）。MFCAD++ 把特征实例序号写在 ``ADVANCED_FACE('N',...)``
的 N 里，N 对应 ``feature_creation.py`` 的 ``feat_names`` 顺序。

几何抽取与无标签粗分类全部复用运行时模块
``plugins/fabbox/fabbox-cadquery/host/step/step_inspect.py``，这里只做三件离线的事：

- **标签对齐**：用 STEP 文本里的曲面类型序列校验 OCC 面序，拿到每面的真实特征；
- **参数先验**：每类的实例数、面数、切深、圆柱半径分布；
- **基线评测**：把无标签粗分类结果和标签比对，输出面级准确率、混淆矩阵与
“每模型出现过哪些粗类”的 P/R。

命令行：

python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/step_features.py                # 全量解析 STEP
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/step_features.py --limit 50     # 每个 split 只跑 50 个
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/step_features.py --reuse        # 用 features/ 缓存重算报告
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/step_features.py --reuse --emit-sizes   # 蒸馏运行时尺寸先验
python3 plugins/fabbox/fabbox-cadquery/benchmark/scripts/step_features.py --no-eval      # 只抽特征，不做基线评测

数据集默认读 ``plugins/fabbox/fabbox-cadquery/benchmark/datasets/mfcadpp``；想放在仓库外就用 ``--dataset-dir``
指向任意目录（目录内仍是 ``raw/MFCAD++_dataset/step`` 与 ``features/``）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATASET_DIR = os.path.join(ROOT, "scripts", "benchmark", "datasets", "mfcadpp")
STEP_DIR = os.path.join(DATASET_DIR, "raw", "MFCAD++_dataset", "step")
FEATURE_DIR = os.path.join(DATASET_DIR, "features")
REPORT_PATH = os.path.join(ROOT, "build", "step-features", "report.json")
PLUGIN_DIR = os.path.join(ROOT, "plugins", "native", "fabbox-cadquery")
SIZES_PATH = os.path.join(PLUGIN_DIR, "data", "machining-feature-sizes.json")
HOST_DIR = os.path.join(PLUGIN_DIR, "host")
if HOST_DIR not in sys.path:
    sys.path.insert(0, HOST_DIR)

from step_inspect import (  # noqa: E402  (需要先插入插件目录)
    annotate_blends, build_model, classify_coarse, map_faces, read_face_metrics,
    read_shape, union_bbox,
)

# feature_creation.py 的 feat_names 顺序，即 ADVANCED_FACE 标签序号。
FEATURE_NAMES = [
    "chamfer", "through_hole", "triangular_passage", "rectangular_passage",
    "6sides_passage", "triangular_through_slot", "rectangular_through_slot",
    "circular_through_slot", "rectangular_through_step", "2sides_through_step",
    "slanted_through_step", "Oring", "blind_hole", "triangular_pocket",
    "rectangular_pocket", "6sides_pocket", "circular_end_pocket",
    "rectangular_blind_slot", "v_circular_end_blind_slot",
    "h_circular_end_blind_slot", "triangular_blind_step", "circular_blind_step",
    "rectangular_blind_step", "round", "stock",
]
STOCK_LABEL = len(FEATURE_NAMES) - 1

# 细类 -> 粗类。粗类是“只看几何能可靠预测”的那一档。
COARSE_OF = {
    "stock": "stock",
    "chamfer": "chamfer",
    "round": "fillet",
    # O 型圈沟槽 = 同心双圆柱 + 环形槽底，几何上是一圈闭合口袋。
    "Oring": "pocket",
    "through_hole": "hole",
    "blind_hole": "hole",
    "triangular_passage": "passage",
    "rectangular_passage": "passage",
    "6sides_passage": "passage",
    # 槽与口袋在包围盒长宽比上不可分（实测中位数 2.03 vs 2.31），统一按口袋评测。
    "triangular_through_slot": "pocket",
    "rectangular_through_slot": "pocket",
    "circular_through_slot": "pocket",
    "rectangular_blind_slot": "pocket",
    "v_circular_end_blind_slot": "pocket",
    "h_circular_end_blind_slot": "pocket",
    "triangular_pocket": "pocket",
    "rectangular_pocket": "pocket",
    "6sides_pocket": "pocket",
    "circular_end_pocket": "pocket",
    "rectangular_through_step": "step",
    "2sides_through_step": "step",
    "slanted_through_step": "step",
    "triangular_blind_step": "step",
    "circular_blind_step": "step",
    "rectangular_blind_step": "step",
}
COARSE_CLASSES = ["stock", "hole", "pocket", "step", "passage",
                  "chamfer", "fillet", "other"]

# 运行时引擎支持的 op -> 参与尺寸统计的 MFCAD 细类。
SIZE_BUCKETS = {
    "hole": ("through_hole", "blind_hole"),
    "slot": ("rectangular_through_slot", "circular_through_slot",
             "triangular_through_slot", "rectangular_blind_slot",
             "v_circular_end_blind_slot", "h_circular_end_blind_slot"),
    "fillet": ("round",),
    "chamfer": ("chamfer",),
}
BUCKET_OF_FEATURE = {name: op for op, names in SIZE_BUCKETS.items() for name in names}

ENTITY_RE = re.compile(r"#(\d+)\s*=\s*([^;]*);", re.S)
ADVANCED_FACE_RE = re.compile(
    r"ADVANCED_FACE\s*\(\s*'([^']*)'\s*,\s*\(([^)]*)\)\s*,\s*#(\d+)", re.S)

# OCC 曲面类型 -> STEP 文本里的实体名，用于校验面序是否对齐。
OCC_TO_STEP_KIND = {
    "plane": "PLANE",
    "cylinder": "CYLINDRICAL_SURFACE",
    "cone": "CONICAL_SURFACE",
    "sphere": "SPHERICAL_SURFACE",
    "torus": "TOROIDAL_SURFACE",
    "bspline": "B_SPLINE_SURFACE",
    "bezier": "BEZIER_SURFACE",
}


# 标签对齐

def read_step_face_labels(path):
    """
    返回 [(label_str, step_surface_name)]，顺序 = 文件里 ADVANCED_FACE 的顺序
    """
    with open(path, "r", encoding="utf-8", errors="ignore") as handle:
        text = handle.read()
    entities = {}
    for match in ENTITY_RE.finditer(text):
        entities[match.group(1)] = match.group(2).strip()
    faces = []
    for match in ADVANCED_FACE_RE.finditer(text):
        surface = entities.get(match.group(3), "")
        name = surface.split("(")[0].strip().upper() if surface else ""
        faces.append((match.group(1), name))
    return faces


def align_labels(text_faces, metrics):
    """
    用曲面类型序列核对 OCC 面序；对不上就放弃标签（不猜）
    """
    if len(text_faces) != len(metrics):
        return None
    for (_, step_name), metric in zip(text_faces, metrics):
        expected = OCC_TO_STEP_KIND.get(metric["surface"])
        if expected is not None and not step_name.startswith(expected):
            return None
    labels = []
    for label, _ in text_faces:
        try:
            labels.append(int(label))
        except ValueError:
            labels.append(None)
    return labels


# 单模型：标签 + 特征实例

def build_feature_instances(faces, labels):
    """
    按标签把面聚成特征实例
    """
    groups = defaultdict(list)
    for index, label in enumerate(labels):
        groups[label].append(index)

    instances = []
    for label, indices in sorted(groups.items(), key=lambda item: str(item[0])):
        if label is None:
            continue
        bbox_min = [float("inf")] * 3
        bbox_max = [float("-inf")] * 3
        area = 0.0
        surface_types = Counter()
        cylinders = []
        for index in indices:
            face = faces[index]
            union_bbox(bbox_min, bbox_max, face)
            area += face["areaMm2"]
            surface_types[face["surface"]] += 1
            if face["surface"] in ("cylinder", "cone") and face["radiusMm"]:
                cylinders.append({
                    "radiusMm": face["radiusMm"],
                    "axis": face["axis"],
                    "heightMm": face["heightMm"],
                    "fullTurn": face["fullTurn"],
                })
        extent = [round(bbox_max[axis] - bbox_min[axis], 4) for axis in range(3)]
        # 切深：圆柱类特征取轴向高度（孔/圆头槽的轴向就是进刀方向），
        # 纯平面特征退回最小外廓（台阶、直槽的槽深都落在这一维）。
        heights = [item["heightMm"] for item in cylinders if item["heightMm"]]
        depth = max(heights) if heights else min(extent)
        instances.append({
            "name": FEATURE_NAMES[label] if label < len(FEATURE_NAMES) else "unknown",
            "label": str(label),
            "faceIndices": indices,
            "faceCount": len(indices),
            "areaMm2": round(area, 3),
            "extentMm": extent,
            "depthMm": round(depth, 4),
            "surfaceTypes": dict(sorted(surface_types.items())),
            "cylinders": cylinders,
        })
    return instances


def extract_model(step_path, split, stem):
    """
    单模型：对齐标签、逐面几何、特征实例
    """
    text_faces = read_step_face_labels(step_path)
    shape = read_shape(step_path)
    occ_faces, adjacency = map_faces(shape)
    metrics = [read_face_metrics(face) for face in occ_faces]
    annotate_blends(shape, metrics)
    labels = align_labels(text_faces, metrics)
    for index, metric in enumerate(metrics):
        metric["label"] = labels[index] if labels else None
        metric["adjacent"] = sorted(adjacency[index])

    model = {
        "schema": "fabbox-step-features/v1",
        "id": "%s/%s" % (split, stem),
        "split": split,
        "stem": stem,
        "faceCount": len(metrics),
        "labelsAligned": labels is not None,
        "faces": metrics,
        "features": [],
    }
    model.update(build_model(metrics))
    if labels is not None:
        instances = build_feature_instances(metrics, labels)
        stock = next((item for item in instances if item["label"] == str(STOCK_LABEL)), None)
        model["stock"] = {
            "bboxMm": model["bboxMm"],
            "faceCount": stock["faceCount"] if stock else 0,
            "areaMm2": stock["areaMm2"] if stock else 0.0,
        }
        model["features"] = [item for item in instances
                             if item["label"] != str(STOCK_LABEL)]
    return model


# 评测与汇总

def evaluate(models):
    """
    面级准确率 + 混淆矩阵 + 模型级“该类特征是否出现”的 P/R。

    不做实例一一配对：几何上互相穿透的两个特征（例如孔的台阶和旁边的
    盲孔）本来就难按连通分量切开，强行配对只会得到无意义的分数
    """
    confusion = defaultdict(Counter)
    presence = defaultdict(Counter)
    face_total = 0
    face_hit = 0
    no_labels = 0
    scorable = set(COARSE_CLASSES) - {"stock", "other"}

    for model in models:
        if not model["labelsAligned"]:
            no_labels += 1
            continue
        predicted = classify_coarse(model)
        truth = []
        for index, face in enumerate(model["faces"]):
            label = face["label"]
            truth.append(COARSE_OF.get(FEATURE_NAMES[label], "other")
                         if label is not None and label < len(FEATURE_NAMES) else "other")
            face_total += 1
            confusion[truth[index]][predicted[index]] += 1
            if truth[index] == predicted[index]:
                face_hit += 1
        actual = {name for name in truth if name in scorable}
        found = {name for name in predicted if name in scorable}
        for name in scorable:
            if name in actual:
                presence[name]["actual"] += 1
            if name in found:
                presence[name]["predicted"] += 1
            if name in actual and name in found:
                presence[name]["matched"] += 1

    per_class = []
    for name in COARSE_CLASSES:
        # stock 只作为背景面参与面级统计：每模型恒有一个，没有区分意义。
        if name in ("other", "stock"):
            continue
        counts = presence[name]
        matched = counts["matched"]
        precision = matched / counts["predicted"] if counts["predicted"] else 0.0
        recall = matched / counts["actual"] if counts["actual"] else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        per_class.append({
            "class": name,
            "actual": counts["actual"],
            "predicted": counts["predicted"],
            "matched": matched,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
        })

    return {
        "modelsEvaluated": len(models) - no_labels,
        "modelsWithoutLabels": no_labels,
        "faceLevel": {
            "total": face_total,
            "correct": face_hit,
            "accuracy": round(face_hit / face_total, 4) if face_total else 0.0,
        },
        "confusion": {truth: dict(row) for truth, row in sorted(confusion.items())},
        "perClass": per_class,
        "macroF1": round(sum(item["f1"] for item in per_class) / len(per_class), 4)
        if per_class else 0.0,
    }


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    position = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return round(ordered[position], 3)


def summarize(models):
    """
    每类特征的实例数、面数、切深（最小外廓）、圆柱半径分布
    """
    instances = defaultdict(list)
    models_with = defaultdict(set)
    for model in models:
        for feature in model["features"]:
            instances[feature["name"]].append(feature)
            models_with[feature["name"]].add(model["id"])

    classes = []
    for name, items in instances.items():
        depths = [item["depthMm"] for item in items if item["depthMm"] is not None]
        radii = [cylinder["radiusMm"]
                 for item in items for cylinder in item["cylinders"]]
        face_counts = [item["faceCount"] for item in items]
        classes.append({
            "id": name,
            "coarse": COARSE_OF.get(name, "other"),
            "instances": len(items),
            "models": len(models_with[name]),
            "faceCountMedian": percentile(face_counts, 0.5),
            "depthMm": {
                "p10": percentile(depths, 0.1),
                "median": percentile(depths, 0.5),
                "p90": percentile(depths, 0.9),
            },
            "radiusMm": {
                "count": len(radii),
                "median": percentile(radii, 0.5),
                "p90": percentile(radii, 0.9),
            } if radii else None,
        })
    classes.sort(key=lambda item: item["instances"], reverse=True)
    return classes


def stats(values):
    return {
        "count": len(values),
        "p10": percentile(values, 0.1),
        "median": percentile(values, 0.5),
        "p90": percentile(values, 0.9),
    }


def emit_sizes(models):
    """
    把特征尺寸蒸馏成运行时可直接读的 JSON，替代原始 STEP 数据
    """
    values = defaultdict(lambda: defaultdict(list))
    models_with = defaultdict(set)
    for model in models:
        for feature in model["features"]:
            op = BUCKET_OF_FEATURE.get(feature["name"])
            if not op:
                continue
            extent = sorted(feature["extentMm"], reverse=True)
            radii = [item["radiusMm"] for item in feature["cylinders"] if item["radiusMm"]]
            models_with[op].add(model["id"])
            if op == "hole":
                values[op]["depthMm"].append(feature["depthMm"])
                if radii:
                    values[op]["diameterMm"].append(2 * percentile(radii, 0.5))
            elif op == "slot":
                values[op]["lengthMm"].append(extent[0])
                values[op]["widthMm"].append(extent[1])
                values[op]["depthMm"].append(extent[2])
            elif op == "fillet":
                values[op]["radiusMm"].extend(radii)
            elif op == "chamfer":
                values[op]["legMm"].append(extent[2])

    ops = {}
    for op, metrics in values.items():
        entry = {
            "classes": list(SIZE_BUCKETS[op]),
            "models": len(models_with[op]),
        }
        entry.update({name: stats(items) for name, items in metrics.items()})
        ops[op] = entry

    payload = {
        "schema": "fabbox-machining-sizes/v1",
        "source": {
            "datasetId": "mfcadpp",
            "models": len(models),
            "license": "CC BY 4.0",
            "attribution": "Colligan, A. R., Robinson, T. T., Nolan, D. C., Hua, Y. & Cao, W. (2022). "
                           "MFCAD++ Dataset. Queen's University Belfast. CC BY 4.0.",
            "doi": "10.17034/d1fec5a0-8c10-4630-b02e-b92dc81df823",
            "note": "由 plugins/fabbox/fabbox-cadquery/benchmark/scripts/step_features.py --emit-sizes 从 MFCAD++ STEP 的标注特征实例统计得到，"
                    "只保留尺寸分位数，不含任何几何或模型文件。",
        },
        "ops": ops,
    }
    os.makedirs(os.path.dirname(SIZES_PATH), exist_ok=True)
    with open(SIZES_PATH, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    return payload


# 入口

def list_steps(limit):
    selected = []
    for split in ("train", "val", "test"):
        directory = os.path.join(STEP_DIR, split)
        if not os.path.isdir(directory):
            continue
        names = sorted(name for name in os.listdir(directory) if name.endswith(".step"))
        if limit:
            names = names[:limit]
        selected.extend((split, os.path.join(directory, name), os.path.splitext(name)[0])
                        for name in names)
    return selected


def load_cached(limit):
    """
    读回 features/ 下的每模型 JSON，跳过耗时的 STEP 重解析
    """
    if not os.path.isdir(FEATURE_DIR):
        return []
    names = sorted(name for name in os.listdir(FEATURE_DIR) if name.endswith(".json"))
    if limit:
        names = names[:limit]
    models = []
    for name in names:
        with open(os.path.join(FEATURE_DIR, name), "r", encoding="utf-8") as handle:
            models.append(json.load(handle))
    return models


def main(argv=None):
    parser = argparse.ArgumentParser(description="MFCAD++ STEP 特征评测（dev-only）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少个（--reuse 时是全局上限）")
    parser.add_argument("--reuse", action="store_true", help="复用 features/ 里的缓存，不重新解析 STEP")
    parser.add_argument("--no-eval", action="store_true", help="跳过粗分类基线评测")
    parser.add_argument("--no-write", action="store_true", help="不写每模型 JSON")
    parser.add_argument("--emit-sizes", action="store_true",
                        help="把特征尺寸蒸馏到插件 data/machining-feature-sizes.json")
    parser.add_argument("--dataset-dir", type=str, default="",
                        help="数据集根目录（默认 plugins/fabbox/fabbox-cadquery/benchmark/datasets/mfcadpp，可指向仓库外）")
    args = parser.parse_args(argv)

    if args.dataset_dir:
        global DATASET_DIR, STEP_DIR, FEATURE_DIR
        DATASET_DIR = os.path.abspath(args.dataset_dir)
        STEP_DIR = os.path.join(DATASET_DIR, "raw", "MFCAD++_dataset", "step")
        FEATURE_DIR = os.path.join(DATASET_DIR, "features")

    models = []
    failures = []
    if args.reuse:
        models = load_cached(args.limit)
        if not models:
            print("没有可复用的缓存：" + FEATURE_DIR, file=sys.stderr)
            return 2
    else:
        if not os.path.isdir(STEP_DIR):
            print("未找到 STEP 子集：" + STEP_DIR, file=sys.stderr)
            print("请先下载 MFCAD_dataset.zip 到 " + os.path.join(DATASET_DIR, "raw"), file=sys.stderr)
            return 2

        steps = list_steps(args.limit)
        if not steps:
            print("STEP 目录为空：" + STEP_DIR, file=sys.stderr)
            return 2

        if not args.no_write:
            os.makedirs(FEATURE_DIR, exist_ok=True)

        for position, (split, path, stem) in enumerate(steps, start=1):
            try:
                model = extract_model(path, split, stem)
            except Exception as exc:  # 单个文件失败不中断批处理
                failures.append({"id": "%s/%s" % (split, stem), "error": str(exc)[:240]})
                continue
            models.append(model)
            if not args.no_write:
                target = os.path.join(FEATURE_DIR, "%s_%s.json" % (split, stem))
                with open(target, "w", encoding="utf-8") as handle:
                    json.dump(model, handle, ensure_ascii=False, separators=(",", ":"))
            if position % 200 == 0 or position == len(steps):
                print("[features] %d/%d" % (position, len(steps)), file=sys.stderr)

    not_aligned = [model["id"] for model in models if not model["labelsAligned"]]
    emitted = emit_sizes(models) if args.emit_sizes else None
    report = {
        "schema": "fabbox-step-features-report/v1",
        "datasetId": "mfcadpp",
        "models": len(models),
        "failures": len(failures),
        "failedModels": failures[:20],
        "labelAlignment": {
            "aligned": len(models) - len(not_aligned),
            "notAligned": len(not_aligned),
            "notAlignedSample": not_aligned[:20],
        },
        "classes": summarize(models),
    }
    if not args.no_eval:
        report["baseline"] = evaluate(models)

    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    with open(REPORT_PATH, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)

    print(json.dumps({
        "models": report["models"],
        "failures": report["failures"],
        "aligned": report["labelAlignment"]["aligned"],
        "classes": len(report["classes"]),
        "faceAccuracy": (report.get("baseline") or {}).get("faceLevel", {}).get("accuracy"),
        "macroF1": (report.get("baseline") or {}).get("macroF1"),
        "report": os.path.relpath(REPORT_PATH, ROOT),
        "sizes": os.path.relpath(SIZES_PATH, ROOT) if emitted else None,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
