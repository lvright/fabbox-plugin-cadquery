/**
 * 图纸 域工具定义
 */
import { TOOL_ASSEMBLY_BUILD, TOOL_DELIVER, TOOL_DRAWING_COMPARE, TOOL_DRAWING_RECONST, TOOL_DRAWING_SET, TOOL_DRAWING_VIEWS, TOOL_DXF_AUDIT, TOOL_DXF_EXTRACT, TOOL_PART_BUILD, TOOL_PART_PLAN, TOOL_PROFILE_EXTRACT, TOOL_SHEET_CENSUS } from '../tool-names.js'

export const DRAWING_TOOL_DEFINITIONS = {}

DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_SET] = {
      name: TOOL_DRAWING_SET,
      description: '【图纸集审计 · 阶段 A】扫描一整套 2D 图纸 PDF（多零件图纸集）并输出审计报告：标题栏（图号/名称/材料/比例）、零件明细表 BOM、图纸树、缺失零件图、图号冲突/借用/重复、矢量可行性与近似视图数。只读审计，不建 3D；结果写入会话工作区 drawing-set/（audit.md / audit.json / bom.json）。当用户提供整套图纸要求生成 3D 时，先调用本工具，再按 BOM 与比例逐件建模。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: '图纸目录的绝对路径（包含 .pdf 文件），例如 /Users/me/drawings/evaporator。也可在后续版本传入单文件列表。' },
          outputSubdir: { type: 'string', description: '会话工作区内的输出子目录，默认 drawing-set。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_VIEWS] = {
      name: TOOL_DRAWING_VIEWS,
      description: '【图纸视图提取 · 阶段 B 原型】对单张/多张 2D 图纸 PDF 做视图分割与尺寸提取：按轮廓线宽/图框切出各视图，裁剪 PNG；用图纸标注反解每张图比例，把轮廓线段、圆孔候选、尺寸文字换算成毫米并写入 JSON。用于逐件建模前的参数提取，不建 3D。输入图纸目录，可指定 files 子集。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: '图纸目录绝对路径（含 .pdf）。' },
          files: { type: 'array', items: { type: 'string' }, description: '可选：只处理这些文件名（如 ["02-01左集流管B.pdf"]）。' },
          outputSubdir: { type: 'string', description: '工作区输出子目录，默认 drawing-set/views。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_PART_BUILD] = {
      name: TOOL_PART_BUILD,
      description: '【逐件建模 · 阶段 C 原型】按图纸参数用参数化模板生成零件：bent_plate（折弯板：宽/高/厚/折边/圆角）或 rect_tube（口型管：宽/高/长/壁厚），自动导出 STEP/STL/PNG 并做包围盒/质量自检。输入参数通常来自 drawing_views_extract 的视图 JSON 与明细表材料重量；仅用于已确认的零件族，复杂特征后续扩展。',
      parameters: {
        type: 'object',
        properties: {
          template: { type: 'string', enum: ['bent_plate', 'rect_tube', 'flat_plate', 'extrude_profile', 'revolve_profile', 'multi_profile', 'visual_hull'], description: '零件族模板。' },
          params: {
            type: 'object',
            description: '模板参数。bent_plate: width,height,thickness,flange,fillet,density；rect_tube: width,height,length,wall,slots{count,pitch,length,width},holes{count,pitch,diameter},density；flat_plate: width,height,thickness,cornerRadius,holes[{x,y,diameter}],slots[{x,y,length,width,angle}],outerSlot{length,width},density；extrude_profile: profile[[x,y],...],thickness,plane,holes[{x,y,diameter}],slots[{x,y,length,width,angle}],density；revolve_profile: profile[[r,z],...],angle,density；multi_profile: base{profile,thickness}, add[{profile,thickness,z}], subtract[{profile,thickness,z}], density；visual_hull: views[{axis:X|Y|Z, profile[[a,b],...], depth}], subtractions[{axis,profile,depth}], density。',
          },
          name: { type: 'string', description: '输出文件基名（默认 model）。' },
          summary: { type: 'string', description: '交付物卡片说明。' },
          profileJson: { type: 'string', description: '可选：drawing_profile_extract 输出的 profile JSON；用于 extrude_profile，自动填入外轮廓与高置信度孔/槽。' },
          minConfidence: { type: 'string', enum: ['high', 'medium', 'low'], description: 'profileJson 自动采纳孔的最低置信度，默认 high。' },
          includeSlots: { type: 'boolean', description: 'profileJson 是否自动采纳槽候选（默认 false，避免文字/尺寸线误判）。' },
          targetVolume: { type: 'number', description: '可选：目标体积 mm³；multi_profile 会搜索 pocket 子集逼近该体积。' },
          bomPath: { type: 'string', description: '可选：BOM JSON/CSV 路径，用于自动读取目标质量。' },
          partName: { type: 'string', description: '可选：BOM 中零件名称（用于匹配质量）。' },
          partCode: { type: 'string', description: '可选：BOM 中件号/代号。' },
        },
        required: ['template', 'params'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_ASSEMBLY_BUILD] = {
      name: TOOL_ASSEMBLY_BUILD,
      description: '【通用装配 · 阶段 D】按通用装配计划（JSON：零件/STEP/box/cylinder/sphere/线性阵列 + 位置/旋转）装配并导出 STEP/STL/PNG；也可用内置示例模板 core_assembly/total_assembly。报告整体包围盒、目标尺寸偏差、AABB 快速筛查与布尔干涉（可用 allowedIntersections 标注允许的插入/接触）。装配计划不绑定具体产品，适用于任意图纸集。',
      parameters: {
        type: 'object',
        properties: {
          plan: { type: 'object', description: '通用装配计划（含 clearanceThreshold/intersectionTolerance）：{ name, targetBbox?, allowedIntersections?:[[labelA,labelB],...], intersectionTolerance?, clearanceThreshold?, parts:[{label,kind:box|cylinder|sphere|step, size/radius/height/path, position, rotation, pattern:{count,pitch,origin}}] }。也可以传计划文件路径字符串。' },
          template: { type: 'string', enum: ['core_assembly', 'total_assembly'], description: '可选内置示例模板（蒸发器示例）；通用场景请用 plan。' },
          params: { type: 'object', description: '内置示例模板参数（仅 template 使用）。' },
          name: { type: 'string', description: '输出基名。' },
        },
        required: ['template', 'params'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_SHEET_CENSUS] = {
      name: TOOL_SHEET_CENSUS,
      description: '【图纸张次/缺页审计】解析图纸集每张 PDF 标题栏的「共N张 第M张」，按图号分组输出张次覆盖与缺页清单（如总成图 7 张只有第 2 张 → 缺阀装配页），用于给装配关系标注 ASSUMPTION。只读图纸目录，报告写入 drawing-set/sheet-census。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: '图纸目录绝对路径（含 PDF）。' },
          auditJson: { type: 'string', description: '可选：drawing_set_audit 产出的 audit.json 路径（复用图号解析）。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 drawing-set/sheet-census。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_COMPARE] = {
      name: TOOL_DRAWING_COMPARE,
      description: '【3D→2D 重投影对比 · 阶段 D 原型】把 STEP 模型按指定视图方向做 HLR 正交投影，与 drawing_views_extract 生成的图纸视图 PNG 做缩放/旋转对齐，输出 IoU、边线覆盖率、平均距离与 overlay 叠图，用于发现轮廓/尺寸偏差。',
      parameters: {
        type: 'object',
        properties: {
          step: { type: 'string', description: 'STEP 路径（工作区相对或绝对）。' },
          drawingPng: { type: 'string', description: '图纸视图 PNG（或整页图；建议用阶段 B 的视图裁剪）。' },
          direction: { type: 'string', enum: ['front', 'back', 'top', 'bottom', 'left', 'right', 'iso'], description: '投影方向，默认 front。' },
          projectionDir: { type: 'array', items: { type: 'number' }, description: '可选：直接指定投影方向向量。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 drawing-set/compare。' },
        },
        required: ['step', 'drawingPng'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_PART_PLAN] = {
      name: TOOL_PART_PLAN,
      description: '【零件计划推断 · 阶段 B→C 通用】读取 drawing_views_extract 生成的视图 JSON，按外包尺寸/最长尺寸/材料厚度/BOM 重量推导候选零件模板（flat_plate / rect_tube / bent_plate）及参数，输出 plan.json 供人工复核后用 drawing_part_build 建模。不绑定具体产品。',
      parameters: {
        type: 'object',
        properties: {
          viewsJson: { type: 'string', description: '阶段 B 视图 JSON 路径（工作区相对或绝对）。' },
          name: { type: 'string', description: '输出计划文件名（默认取图名）。' },
          material: { type: 'string', description: '标题栏材料文本，如 "3003,T1.2"，用于提取厚度。' },
          thickness: { type: 'number', description: '可选：直接给厚度。' },
          weightG: { type: 'number', description: '可选：BOM 单件重量，用于反推管壁厚。' },
          density: { type: 'number', description: '可选：材料密度 g/cm3，默认 2.7。' },
          outputSubdir: { type: 'string', description: '输出目录，默认 drawing-set/part-plans。' },
        },
        required: ['viewsJson'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_RECONST] = {
      name: TOOL_DRAWING_RECONST,
      description: '【图纸 → 3D · 确定性重建】读取 DWG/DXF/PDF（单文件或整个目录）：复用插件既有图纸解析提取视图/轮廓/孔/尺寸 → cad-ir/v1 → 重建核心（默认单视图 profile_extrude，可替换为 lab 多视图核心）→ 输出每件 STEP/STL/PNG + 2D 重投影 overlay + recon.json + recon-report.md（bbox/体积/重投影 IoU/假设/needsReview）。几何不靠 LLM 猜测；needsReview=是 的零件只是待确认结果，必须人工确认，禁止声称已通过自检或可直接制造。策略 multi_view/section_sweep/revolve 依赖 lab 核心就绪（设置 reconCorePath / FABBOX_DRAWING_RECON_CORE），未就绪时会明确报错而不是硬猜。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: 'DWG/DXF/PDF 文件或包含它们的目录（工作区相对或绝对只读路径）。' },
          part: { type: 'string', description: '可选：只重建名称/图号/文件名包含该子串的零件。' },
          parts: { type: 'array', items: { type: 'string' }, description: '可选：多个零件名/图号子串。' },
          strategy: { type: 'string', enum: ['auto', 'profile_extrude', 'multi_view', 'section_sweep', 'revolve'], description: '重建策略，默认 auto→profile_extrude；多视图策略需 lab 核心就绪。' },
          thickness: { type: 'number', description: '显式板厚 mm（优先级最高；不传时从与主视图共享尺寸的侧视图推断）。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 drawing-set/recon。' },
          formats: { type: 'array', items: { type: 'string', enum: ['step', 'stl', 'png'] }, description: '输出格式，默认全部（重投影 overlay 始终生成）。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_DXF_EXTRACT] = {
      name: TOOL_DXF_EXTRACT,
      description: '【DWG/DXF 输入 · 通用】读取 DWG/DXF：DWG 自动用 ODA File Converter headless 程序化转 DXF（质量门禁；LibreDWG 仅兜底）→ ezdxf 解析几何/标注/文字/图层，输出每张图的视图与比例 JSON。先确认零件名/材料/板厚/数量，再 drawing_part_plan / drawing_part_build；禁止用摊平线框猜细节。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: 'DWG 或 DXF 文件路径，或包含它们的目录。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 drawing-set/vector。' },
          clean: { type: 'boolean', description: '提取前先做几何清理（端点吸附/去重/退化删除），默认 false。' },
          toleranceMm: { type: 'number', description: '清理容差，默认 0.01 mm；只对 clean=true 生效。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_DXF_AUDIT] = {
      name: TOOL_DXF_AUDIT,
      description: '【DWG/DXF 图纸集审计 · 通用】扫描目录内 .dwg/.dxf：自动转换/解析标题栏、BOM、视图；输出覆盖率/缺图/无 BOM/无图号/失败清单。适合 DWG 图纸集，不绑定具体产品。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: '包含 .dwg/.dxf 的目录。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 drawing-set/vector-audit。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_PROFILE_EXTRACT] = {
      name: TOOL_PROFILE_EXTRACT,
      description: '【通用轮廓提取】从阶段 B 的视图 PNG 提取最大外轮廓并换算为 mm 点列（profile），用于 drawing_part_build 的 extrude_profile / revolve_profile。DXF 矢量视图会透出 profileClosed/hatchModel；剖面视图可传 hatchMode=material 用 HATCH 材料轮廓 + 空腔 pocket 建模。',
      parameters: {
        type: 'object',
        properties: {
          viewsJson: { type: 'string', description: '阶段 B 生成的视图 JSON（工作区相对或绝对）。' },
          viewIndex: { type: 'number', description: '可选：视图序号，默认取最大视图。' },
          png: { type: 'string', description: '可选：直接指定视图 PNG；默认用 JSON 里的 png。' },
          hatchMode: { type: 'string', enum: ['outer', 'material'], description: '可选：outer（默认，外轮廓）或 material（剖面视图用 HATCH 材料轮廓 + 空腔 pocket 建模）。' },
          outputSubdir: { type: 'string', description: '输出目录，默认 drawing-set/profiles。' },
        },
        required: ['viewsJson'],
        additionalProperties: false,
      },
    }

DRAWING_TOOL_DEFINITIONS[TOOL_DELIVER] = {
      name: TOOL_DELIVER,
      description: '【交付包】把当前会话工作区的 drawing-set/（审计/视图/轮廓/对比）与 cad/（零件/装配 STEP/STL/PNG）收集到交付目录，生成 DELIVERY.md 和可选 zip。默认输出到 ~/Downloads/Fabbox/<name>/；禁止写入项目/会话工作区（含工作区内 deliverables/）。需要交付时先询问用户目标目录，用户未指定再用默认下载目录。',
      parameters: {
        type: 'object',
        properties: {
          name: { type: 'string', description: '交付包名称，默认 drawing-3d-delivery。' },
          outDir: { type: 'string', description: '可选：交付包目标目录的绝对路径（包内容直接写入该目录），默认 ~/Downloads/Fabbox/<name>/；必须位于当前会话工作区之外。' },
        },
        additionalProperties: false,
      },
    }

