"""
DWG -> DXF 程序化转换 + 质量门禁（无 GUI）。

优先调用 ODA File Converter（headless CLI，保留布局/块/属性）；没有 ODA 时退回
LibreDWG 的 dwg2dxf，但**必须通过质量门禁**才允许用于 3D/澄清，否则明确失败并提示
安装 ODA 或提供 CAD 导出的 DXF，避免像“摊平 DXF”那样静默产出不可用数据。

CLI::

python3 dwg_convert.py '{"path":"<dwg或目录>","outputDir":"<dir>","allowLossy":false}'

stdout 末行：``FABBOX_DWG_CONVERT_RESULT {json}``
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from typing import Any, Dict, List, Optional

MARKER = "FABBOX_DWG_CONVERT_RESULT "
RESULT_SCHEMA = "fabbox-dwg-convert/v1"

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 开发态路径比安装态多 plugins/cad 三层；以 native 段判断仓库根，避免硬编码层数。
PARTS = PLUGIN_DIR.split(os.sep)
if 'native' in PARTS:
    HOME_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(PLUGIN_DIR)))
else:
    HOME_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))
REPO_ROOT = HOME_ROOT
HOME_DIR = HOME_ROOT
ODA_CANDIDATES = [
    os.path.join(REPO_ROOT, ".fabbox-dsh-runtime", "home", "tools",
                 "ODAFileConverter.app", "Contents", "MacOS", "ODAFileConverter"),
    os.path.join(HOME_DIR, "tools", "ODAFileConverter.app", "Contents", "MacOS", "ODAFileConverter"),
    os.path.join(os.path.expanduser("~/.fabbox-dsh"), "tools",
                 "ODAFileConverter.app", "Contents", "MacOS", "ODAFileConverter"),
    "/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter",
    "/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter",
    "/Applications/ODAFileConverter 25.4.app/Contents/MacOS/ODAFileConverter",
    "/Applications/ODAFileConverter 25.12.app/Contents/MacOS/ODAFileConverter",
    "/opt/homebrew/bin/ODAFileConverter",
    "/usr/local/bin/ODAFileConverter",
]
LIBREDWG_CANDIDATES = ["dwg2dxf", "/opt/homebrew/bin/dwg2dxf", "/usr/local/bin/dwg2dxf"]


def find(candidates: List[str], env_name: str) -> Optional[str]:
    configured = os.environ.get(env_name, "").strip()
    if configured and os.path.isfile(configured):
        return configured
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        resolved = shutil.which(candidate) if os.path.basename(candidate) == candidate else None
        if resolved:
            return resolved
    return None


def find_oda() -> Optional[str]:
    return find(ODA_CANDIDATES, "ODA_FILE_CONVERTER")


def find_libredwg() -> Optional[str]:
    return find(LIBREDWG_CANDIDATES, "DWG2DXF")


def validate_dxf(path: str) -> Dict[str, Any]:
    """
    返回 DXF 结构指标 + 是否可用于 3D/澄清（不是所有 2D 场景都要求块/属性）
    """
    import ezdxf
    result: Dict[str, Any] = {"path": path, "ok": False, "errors": [], "warnings": [], "metrics": {}}
    try:
        doc = ezdxf.readfile(path)
    except Exception as exc:
        result["errors"].append("DXF 不可读：%s" % str(exc)[:300])
        return result
    msp = doc.modelspace()
    layouts = [(layout.name, len(layout)) for layout in doc.layouts]
    inserts = list(msp.query("INSERT"))
    attribs = sum(len(list(insert.attribs)) for insert in inserts)
    attdefs = len(list(msp.query("ATTDEF")))
    texts = len(list(msp.query("TEXT MTEXT")))
    dimensions = len(list(msp.query("DIMENSION")))
    entities = len(msp)
    extmin = doc.header.get("$EXTMIN")
    extmax = doc.header.get("$EXTMAX")
    finite_ext = True
    for pair in (extmin, extmax):
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            finite_ext = False
            continue
        for value in pair[:2]:
            try:
                if abs(float(value)) > 1e12:
                    finite_ext = False
            except Exception:
                finite_ext = False
    result["metrics"] = {
        "dxfversion": doc.dxfversion, "insunits": doc.header.get("$INSUNITS"),
        "entities": entities, "layouts": layouts, "blocks": len(doc.blocks),
        "inserts": len(inserts), "attribs": attribs, "attdefs": attdefs,
        "texts": texts, "dimensions": dimensions,
        "extmin": extmin, "extmax": extmax, "finiteExtents": finite_ext,
    }
    if entities < 50:
        result["errors"].append("实体过少（%d），疑似空/截断 DXF" % entities)
    if len(doc.blocks) < 5:
        result["warnings"].append("块定义只有 %d 个：图纸的标题栏/标准件块可能已丢失" % len(doc.blocks))
    if len(inserts) == 0:
        result["warnings"].append("没有块参照（INSERT）：图纸可能被摊平，标题栏/属性/装配结构不可靠")
    if attribs == 0 and attdefs == 0:
        result["warnings"].append("没有块属性：标题栏的零件名/材料/板厚/图号不可读")
    if dimensions == 0:
        result["warnings"].append("没有 DIMENSION 实体：标注可能被拆成线/文字，尺寸不可直接复用")
    if not finite_ext:
        result["errors"].append("$EXTMIN/$EXTMAX 非法或超出 ±1e12：CAD 缩放/编辑会异常")
    # 3D/澄清用途的硬要求：至少块结构或布局 + 文字；否则只能作为视觉参考
    usable = entities >= 50 and finite_ext and (len(doc.blocks) >= 5 or len(inserts) > 0)
    result["ok"] = usable
    return result


def runValue(cmd: List[str], timeout: int = 300) -> Dict[str, Any]:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    return {"returncode": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", "replace")[-2000:],
            "stderr": proc.stderr.decode("utf-8", "replace")[-2000:]}


def convert_with_oda(source: str, out_dir: str) -> Dict[str, Any]:
    oda = find_oda()
    if not oda:
        raise FileNotFoundError("未安装 ODA File Converter（设置 ODA_FILE_CONVERTER 或安装到 /Applications）")
    os.makedirs(out_dir, exist_ok=True)
    work_in = tempfile.mkdtemp(prefix="dwg-in-")
    try:
        shutil.copyfile(source, os.path.join(work_in, os.path.basename(source)))
        # ODA CLI 参数依次为：inDir、outDir、outVersion、outType、recurse、audit、filter
        cmd = [oda, work_in, out_dir, "ACAD2018", "DXF", "0", "1", "*.DWG"]
        result = runValue(cmd, 600)
        candidates = [os.path.join(out_dir, name) for name in os.listdir(out_dir)
                      if name.lower().endswith(".dxf")]
        if not candidates:
            raise RuntimeError("ODA 未生成 DXF：%s" % result["stderr"][-500:])
        target = max(candidates, key=os.path.getmtime)
        return {"converter": "oda", "path": target, "command": cmd, "result": result}
    finally:
        shutil.rmtree(work_in, ignore_errors=True)


def convert_with_libredwg(source: str, out_dir: str, minimal: bool = False) -> Dict[str, Any]:
    dwg2dxf = find_libredwg()
    if not dwg2dxf:
        raise FileNotFoundError("未安装 LibreDWG dwg2dxf")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(source))[0]
    target = os.path.join(out_dir, base + ("-min.dxf" if minimal else ".dxf"))
    flags = ["-m"] if minimal else []
    result = runValue([dwg2dxf, "-y", *flags, "-o", target, source], 300)
    if not os.path.isfile(target) or os.path.getsize(target) < 100:
        raise RuntimeError("dwg2dxf 未生成 DXF：%s" % result["stderr"][-500:])
    return {"converter": "libredwg", "path": target, "minimal": minimal,
            "command": [dwg2dxf, "-y", *flags], "result": result}


def convert(source: str, out_dir: str, allow_lossy: bool = False,
            converter: str = "auto") -> Dict[str, Any]:
    source = os.path.abspath(source)
    if source.lower().endswith(".dxf"):
        validation = validate_dxf(source)
        return {"ok": validation["ok"], "source": source, "converter": "already-dxf",
                "dxf": source, "validation": validation, "errors": validation["errors"]}
    if not os.path.isfile(source):
        raise FileNotFoundError("DWG 不存在：%s" % source)
    attempts = []
    chosen = None
    if converter in ("auto", "oda"):
        try:
            chosen = convert_with_oda(source, out_dir)
        except Exception as exc:
            attempts.append({"converter": "oda", "error": str(exc)[:300]})
    if chosen is None and converter in ("auto", "libredwg"):
        for minimal in (False, True):
            try:
                chosen = convert_with_libredwg(source, out_dir, minimal=minimal)
                break
            except Exception as exc:
                attempts.append({"converter": "libredwg", "minimal": minimal, "error": str(exc)[:300]})
    if chosen is None:
        return {"ok": False, "source": source, "attempts": attempts,
                "error": "没有可用的 DWG 转换器（ODA/LibreDWG 都失败）"}
    validation = validate_dxf(chosen["path"])
    ok = validation["ok"] or allow_lossy
    warnings = list(validation["warnings"])
    if not validation["ok"]:
        warnings.insert(0, "转换结果未通过质量门禁（块/属性/布局/范围丢失），不建议用于 3D/澄清")
    return {"ok": ok, "source": source, "converter": chosen.get("converter"),
            "dxf": chosen["path"], "validation": validation,
            "attempts": attempts, "warnings": warnings,
            "needsOda": (chosen.get("converter") == "libredwg" and not validation["ok"])}


def run(config: Dict[str, Any]) -> Dict[str, Any]:
    path = config.get("path")
    out_dir = os.path.abspath(str(config.get("outputDir") or os.path.join(os.getcwd(), "dwg-converted")))
    allow_lossy = bool(config.get("allowLossy"))
    converter = str(config.get("converter") or "auto")
    if not path:
        raise RuntimeError("缺少参数 path（DWG 文件或目录）")
    files: List[str] = []
    if os.path.isdir(path):
        files = [os.path.join(path, name) for name in sorted(os.listdir(path))
                 if name.lower().endswith(".dwg")]
    else:
        files = [path]
    results = [convert(file, out_dir, allow_lossy=allow_lossy, converter=converter) for file in files]
    return {"ok": all(item.get("ok") for item in results), "schema": RESULT_SCHEMA,
            "outputDir": out_dir, "results": results,
            "converterFound": {"oda": find_oda(), "libredwg": find_libredwg()}}


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        config = json.loads(argv[0]) if argv else {}
        payload = run(config)
    except Exception as exc:  # noqa: BLE001
        print(MARKER + json.dumps({"ok": False, "error": str(exc),
                                   "trace": traceback.format_exc(limit=4)}, ensure_ascii=False))
        return 1
    print(MARKER + json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
