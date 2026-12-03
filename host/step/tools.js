/**
 * STEP 域工具定义
 */
import { TOOL_DXF_CLEAN, TOOL_STEP_HEAL, TOOL_STEP_INSPECT } from '../tool-names.js'

export const STEP_TOOL_DEFINITIONS = {}

STEP_TOOL_DEFINITIONS[TOOL_STEP_INSPECT] = {
      name: TOOL_STEP_INSPECT,
      description: '【STEP 特征识别】导入已有 .step/.stp，返回包围盒/体积/实体数和加工特征清单（孔/口袋/台阶/通道/倒角/圆角，带直径、切深、外廓）。只读，不写文件。几何规则识别：fillet/hole/pocket/step 高可信，passage/chamfer 中等；槽并入口袋，细长程度看 extentMm。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: 'STEP 文件路径（绝对路径或相对会话工作区）。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

STEP_TOOL_DEFINITIONS[TOOL_STEP_HEAL] = {
      name: TOOL_STEP_HEAL,
      description: '【STEP 几何清理】ShapeFix 容差修复 + 共面/共圆柱碎面合并，输出清理后的 STEP 与前后对比（面/壳/实体/自由边/体积/合法性）。修完不合法、实体变少或体积漂移超 1% 会自动退回原几何。用在导入外部 STEP 当基准/装配件之前。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: 'STEP 文件路径（绝对路径或相对会话工作区）。' },
          toleranceMm: { type: 'number', description: '缝合/修复容差，默认 0.001 mm。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 cad/healed。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

STEP_TOOL_DEFINITIONS[TOOL_DXF_CLEAN] = {
      name: TOOL_DXF_CLEAN,
      description: '【DXF 几何清理】端点吸附（容差聚类）、重复线/圆合并、零长度与零半径实体删除、$INSUNITS 单位归一，输出清理后的 DXF 与前后对比。用在 DWG/DXF 转 3D 之前，治“看着闭合实际断开”“同一段线画两遍”“比例差 25.4 倍”。只支持 .dxf。',
      parameters: {
        type: 'object',
        properties: {
          path: { type: 'string', description: 'DXF 文件路径（绝对路径或相对会话工作区）。' },
          toleranceMm: { type: 'number', description: '端点吸附/重复判定容差，默认 0.01 mm。' },
          scaleToMm: { type: 'boolean', description: '是否按 $INSUNITS 缩放到 mm（默认 false，只报告不缩放）。' },
          outputSubdir: { type: 'string', description: '工作区输出目录，默认 cad/cleaned。' },
        },
        required: ['path'],
        additionalProperties: false,
      },
    }

