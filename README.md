# fabbox-cadquery · 自然语言生成 2D / 3D CAD 图纸

Fabbox 主机侧插件：把 **CADQuery（OCCT / OpenCascade）** 接入 Agent 工具链。
大模型根据用户的自然语言描述写出 CADQuery Python，本插件在工作区内执行并导出：

- **3D**：STEP（.step）、STL（.stl），以及自动渲染的 PNG 预览图
- **2D**：DXF（.dxf）、SVG（.svg）截面/轮廓图纸
- 输出统一写入当前会话工作区的 `cad/` 目录，并注册交付物卡片（PNG / SVG 可直接在右侧预览）

> 2026-11 起本插件不再包含 `fabbox_cad` 原生内核（design spec → headless CLI）。

## 工作方式

1. 用户说「做一个 120×80 的安装板，四角 M4 孔，中间 30mm 圆凸台，边角 R3」；
2. Agent 先调用 `cadquery_reference` 获取速查示例（可选），再写 CADQuery 代码；
3. Agent 调用 `cadquery_generate`：

```json
{
  "name": "mounting-plate",
  "summary": "120×80 安装板，四角 M4，中央凸台",
  "formats": ["step", "stl", "dxf", "svg"],
  "script": "result = cq.Workplane(\"XY\").box(120, 80, 8).faces(\">Z\").workplane().rect(90, 50, forConstruction=True).vertices().hole(4.5).edges(\"|Z\").fillet(3)"
}
```

4. 插件执行脚本 → 导出文件 → 返回文件列表、体积、包围盒**与脚本自身的 stdout**（自检 print 不再丢失），并注册交付物卡片。

## 工具

| 工具 | 用途 |
| --- | --- |
| `cadquery_generate` | 执行 CADQuery 脚本并导出 STEP/STL/DXF/SVG + PNG 预览；返回体积/包围盒/脚本输出 |
| `cadquery_reference` | 返回 CADQuery/OCCT 速查与示例（建模、孔、圆角、截面、装配） |
| `cadquery_local` | 不用 LLM 的本地参数化模板（plate / bracket / flange / shaft / hinge） |
| `cad_step_inspect` | STEP 特征识别与质量统计（孔/槽/台阶/通道/倒角/圆角） |
| `cad_step_heal` | STEP 修复（缝合/清理）后重新导出 |
| `cad_dxf_clean` | DXF 几何清理（重复线/零长线/细缝） |
| `drawing_compare` | 单件 3D→2D 重投影叠图（IoU / 边线覆盖率 / overlay） |

## 图纸 → 3D 确定性重建（drawing_reconstruct）

单件/整套 2D 图纸（DWG/DXF/PDF）→ 3D 的首选链路：先把图纸解析成 CAD-IR（视图/轮廓/孔/尺寸/校准），
再由内置重建核心（`host/drawing/recon_core/`，vendored 自实验验证流水线）求解，并用**尺寸对账 + HLR 重投影 +
拓扑/体积/孔数自检**做闸门。几何不靠 LLM 猜测；`needsReview=true` 的零件必须人工确认，禁止声称可制造。

| 工具 | 用途 |
| --- | --- |
| `drawing_reconstruct` | 图纸文件/目录 → 逐件 STEP/STL/PNG + 重投影 overlay + `recon.json`（bbox/体积/孔/IoU/假设/needsReview）+ `recon-report.md` |
| `drawing_dxf_extract` / `drawing_dxf_audit` | DWG/DXF 读取与几何/标注/图层审计 |
| `drawing_profile_extract` | 单视图轮廓提取，供 `cad_2d_to_3d` 拉伸 |
| `cad_2d_to_3d`（cad-convert） | 仅适合**单个闭合轮廓**拉伸；多视图/图框图纸会被拆图检测拦下并提示改用 `drawing_reconstruct` |

能力边界、质量口径、真实素材实测数据见 [`docs/CAD/图纸确定性重建.md`](../../../docs/CAD/图纸确定性重建.md)；
回归 `pnpm run verify:drawing-recon`。

## 图纸集 → 3D（通用）

按整套 2D 图纸（总成/组件/零件/明细表）生成真实零件级 3D：

| 工具 | 用途 |
| --- | --- |
| `drawing_set_audit` | 图纸集审计：BOM、缺图、图号冲突、比例、材料 |
| `drawing_views_extract` | 每张图的视图切分、线段/圆孔/尺寸换算 mm |
| `drawing_part_build` | 参数化零件模板（板/管/折弯板/轮廓拉伸/回转/多轮廓/hull） |
| `drawing_assembly_build` | 通用装配计划（零件/STEP/位移/阵列 + 配合求解 + 干涉） |
| `drawing_sheet_census` | 图纸张次/缺页审计：解析标题栏「共N张 第M张」，按产品代号汇总主套/借用件子套覆盖率，缺页转为 assumptions |
| `drawing_compare` | 单件 3D→2D 重投影叠图 |
| `drawing_deliver` | 交付包（DELIVERY.md + zip）；默认输出到 `~/Downloads/Fabbox/<name>/`，也可传 `outDir`（绝对路径，必须在会话工作区外）；禁止在项目/工作区内创建 `deliverables/` |

脚本约定：

- `cq` / `cadquery` / `exporters` 已预导入；
- 把最终 `Workplane` / `Shape` / `Assembly` 赋给 `result`；
- 不要手动 `exporters.export` 到任意路径，插件统一导出到工作区；
- 单位默认 mm，2D 图纸用 `.section()` 或 2D Workplane。

## 2D 工程图

本插件不再内置 2D 出图引擎；需要 STEP/IGES/STL → SVG/DXF/PNG/PDF/DWG 工程图时，调用同仓库的
`fabbox-cad-convert` 工具 `cad_3d_to_2d`。CadQuery 脚本链路只负责 3D 几何与基础预览。

## 安装与配置

Fabbox：设置 → 插件 → 添加插件 → 本地文件夹，选择本目录，选择全局作用域并启用。

运行时依赖：

```bash
python3 -c "import cadquery, OCP; print(cadquery.__version__)"
# 若缺失：
python3 -m pip install cadquery
```

插件自动探测 `python3`、`/opt/anaconda3/bin/python3`、`/opt/homebrew/bin/python3` 等解释器。
也可在「设置 → 插件 → CADQuery 图纸生成 → 配置」中填写 Python 路径，或设置环境变量
`FABBOX_CADQUERY_PYTHON`。可选配置：单次超时（默认 180s）、输出子目录（默认 `cad`）。

## 安全边界

- 插件 host 半部在 Electron 主进程运行，属于受信任代码（与 Fabbox 插件模型一致）；
- 生成的 Python 以子进程运行，只继承最小环境（PATH / HOME / LANG / PYTHONIOENCODING / MPLCONFIGDIR），
  不会拿到 DeepSeek API Key、代理或云端凭据；
- 输出目录强制在当前会话工作区内，单文件上限 120MB，超时（默认 180s）会终止子进程；
- 脚本仍可访问当前用户可写的文件，请只对可信任务启用本插件。

## 验收

```bash
pnpm run verify:drawing-recon   # 图纸 → 3D 确定性重建
pnpm run verify:image-cad       # 图片 → CAD 真图链路
pnpm run verify:bench           # 产品无关 CAD 基准（suite / dataset 用例）
```

## 已知限制

- 3D 预览目前是插件渲染的 PNG 等轴测图；原生 STEP 查看器只做展示，不可编辑；
- DXF 在 Fabbox 预览里按文本打开，SVG / PNG 才能以图片形式预览；
- CADQuery 建模质量取决于 Agent 写出的脚本，复杂装配/工程图建议多次迭代；
- 需要本机 Python 环境含 cadquery + OCP（本次验收环境：Python 3.12.2 / cadquery 2.8.0）。
