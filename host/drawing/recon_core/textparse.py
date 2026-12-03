"""
工程图文字解析：尺寸候选、比例标注、剖视/详图标签、形位公差等。

只做分类与结构化，不做几何关联（几何关联在 calibrate.py / ir_from_pdf.py）
"""
import math
import re

from pdfgeom import MM_PER_PT

# 尺寸文字模式（先去掉所有空白再匹配） ----
DIAMETER_RE = re.compile(r"^(?:(\d+)\s*[-*×]?\s*)?(?:Ø|Φ|φ|ϕ|%%C|D)\s*(\d+(?:\.\d+)?)"
                         r"(?:\s*([+-]\s*\d+(?:\.\d+)?))?$")
RADIUS_RE = re.compile(r"^(?:(\d+)\s*[-*×]?\s*)?(?:SR|R)\s*(\d+(?:\.\d+)?)"
                       r"(?:\s*([+-]\s*\d+(?:\.\d+)?))?$", re.I)
THREAD_RE = re.compile(r"^M\s*(\d+(?:\.\d+)?)\s*(?:[×*x]\s*(\d+(?:\.\d+)?))?$", re.I)
ANGLE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*°$")
CHAMFER_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*[×*x]\s*45\s*°$")
PITCH_RE = re.compile(r"^(\d+)\s*[×*x]\s*(\d+(?:\.\d+)?)\s*(?:\(=\s*(\d+(?:\.\d+)?)\))?")
LINEAR_RE = re.compile(r"^(\d+(?:\.\d+)?)(?:\s*[±+-]\s*(\d+(?:\.\d+)?))?"
                       r"(?:\s*\(([^)]*)\))?\s*(?:[A-Za-z\u4e00-\u9fa5]{0,6})?$")
TOLERANCE_ONLY_RE = re.compile(r"^[+\-−]?\s*\d+(?:\.\d+)?$")
REFERENCE_RE = re.compile(r"^\(?=\s*(\d+(?:\.\d+)?)\s*\)?$")
THICKNESS_RE = re.compile(r"^(?:t|T|δ|板厚)\s*[=＝]?\s*(\d+(?:\.\d+)?)$")
SCALE_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)")
SECTION_RE = re.compile(r"^([A-Za-z])\s*[-—－~]\s*([A-Za-z])$")
DETAIL_RE = re.compile(r"^([A-Za-z])\s*/\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)$")
VIEW_WORDS_RE = re.compile(r"(剖视|剖面|局部放大|放大图|向视|展开图|轴测|详图)")
GEOM_TOL_RE = re.compile(r"(⊥|∥|∠|◎|⌒|↗|○|●|□|⌀)")
RADIUS_NOTE = ("配作", "配做", "借用", "展开", "至交点", "理论", "参考")

DIMENSION_KINDS = {"linear", "diameter", "radius", "angle", "thread", "chamfer", "pitch", "thickness"}


def normalize(text):
    return re.sub(r"\s+", "", str(text or ""))


def label_height(label):
    return max(0.5, label["bbox"][3] - label["bbox"][1])


def classify_label(label):
    """
    把一条文字标签分类为尺寸/比例/剖视/其他。返回 dict 或 None
    """
    raw = str(label.get("text") or "")
    text = normalize(raw).replace("，", ",")
    if not text:
        return None
    entry = {
        "text": raw.strip(),
        "bbox": label["bbox"],
        "size": label["size"],
        "dir": label["dir"],
        "center": [(label["bbox"][0] + label["bbox"][2]) / 2.0,
                   (label["bbox"][1] + label["bbox"][3]) / 2.0],
        "heightPt": label_height(label),
    }
    match = DETAIL_RE.match(text)
    if match:
        return dict(entry, token="detail_scale", letter=match.group(1).upper(),
                    realPerPaper=float(match.group(4)) / float(match.group(3)))
    match = SECTION_RE.match(text)
    if match and match.group(1).upper() == match.group(2).upper():
        return dict(entry, token="section_label", letter=match.group(1).upper())
    match = SCALE_RE.search(text)
    if match and len(text) <= 12:
        try:
            left, right = float(match.group(1)), float(match.group(2))
        except ValueError:
            left = right = 0
        if left > 0 and right > 0 and 0.02 <= right / left <= 50:
            return dict(entry, token="scale", realPerPaper=right / left,
                        scaleText=match.group(0))
    if VIEW_WORDS_RE.search(text):
        return dict(entry, token="view_word", word=VIEW_WORDS_RE.search(text).group(1))
    if GEOM_TOL_RE.search(text):
        return dict(entry, token="tolerance_note")
    match = THICKNESS_RE.match(text)
    if match:
        return dict(entry, token="dimension", kind="thickness", value=float(match.group(1)),
                    count=None, note="")
    match = CHAMFER_RE.match(text)
    if match:
        return dict(entry, token="dimension", kind="chamfer", value=float(match.group(1)),
                    count=None, note="")
    match = THREAD_RE.match(text)
    if match:
        note = ""
        if match.group(2):
            note = "threadLength=" + match.group(2)
        return dict(entry, token="dimension", kind="thread", value=float(match.group(1)),
                    count=None, note=note)
    match = DIAMETER_RE.match(text)
    if match:
        count = int(match.group(1)) if match.group(1) else None
        return dict(entry, token="dimension", kind="diameter", value=float(match.group(2)),
                    count=count, note="")
    match = RADIUS_RE.match(text)
    if match:
        count = int(match.group(1)) if match.group(1) else None
        return dict(entry, token="dimension", kind="radius", value=float(match.group(2)),
                    count=count, note="")
    match = ANGLE_RE.match(text)
    if match:
        return dict(entry, token="dimension", kind="angle", value=float(match.group(1)),
                    count=None, note="")
    match = PITCH_RE.match(text)
    if match:
        note = ""
        if match.group(3):
            note = "total=%s" % match.group(3)
        return dict(entry, token="dimension", kind="pitch", value=float(match.group(2)),
                    count=int(match.group(1)), note=note)
    if REFERENCE_RE.match(text):
        return dict(entry, token="reference", value=float(REFERENCE_RE.match(text).group(1)))
    match = LINEAR_RE.match(text)
    if match:
        value = float(match.group(1))
        note_parts = []
        if match.group(2):
            note_parts.append("tol±" + match.group(2))
        if match.group(3):
            note_parts.append("(" + match.group(3) + ")")
        note = " ".join(note_parts)
        return dict(entry, token="dimension", kind="linear", value=value, count=None,
                    note=note, tolerance=match.group(2))
    return dict(entry, token="text")


def classify_labels(labels):
    items = []
    for label in labels:
        entry = classify_label(label)
        if entry is not None:
            items.append(entry)
    return items


def find_local_scales(items, title_rect, page_diagonal_pt, frame_rect=None):
    """
    标题栏之外的比例标注（局部放大图/剖视比例）
    """
    result = []
    for item in items:
        if item.get("token") != "scale":
            continue
        if title_rect is not None and title_rect[0] - 2 <= item["center"][0] <= title_rect[2] + 2 \
                and title_rect[1] - 2 <= item["center"][1] <= title_rect[3] + 2:
            continue
        result.append(item)
    return result


def median_text_height(items, minimum=2.0):
    heights = sorted(item["heightPt"] for item in items if item.get("token") == "dimension")
    if not heights:
        heights = sorted(item["heightPt"] for item in items)
    if not heights:
        return 6.0
    return max(minimum, heights[len(heights) // 2])


def dimension_value(item):
    """
    尺寸的"名义值"，用于校准与展示
    """
    if item.get("token") != "dimension":
        return None
    kind = item.get("kind")
    if kind in ("linear", "diameter", "radius", "angle", "chamfer", "thickness"):
        return float(item["value"])
    if kind == "thread":
        return float(item["value"])
    if kind == "pitch":
        return float(item["value"]) * float(item.get("count") or 1)
    return None


def describe_dimension(item):
    kind = item.get("kind", "unknown")
    value = dimension_value(item)
    if kind == "diameter":
        return "Ø%s" % fmt(value)
    if kind == "radius":
        return "R%s" % fmt(value)
    if kind == "thread":
        return item["text"]
    if kind == "pitch":
        return "%s*%s" % (item.get("count"), fmt(item.get("value")))
    if kind == "angle":
        return "%s°" % fmt(value)
    return fmt(value)


def fmt(value):
    if value is None:
        return "?"
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return ("%.3f" % value).rstrip("0").rstrip(".")
