/**
 * CADQuery 域工具定义
 */
import { TOOL_GENERATE, TOOL_LOCAL, TOOL_REFERENCE } from '../tool-names.js'

export const CADQUERY_TOOL_DEFINITIONS = {}

CADQUERY_TOOL_DEFINITIONS[TOOL_GENERATE] = {
      name: TOOL_GENERATE,
      description: '【自由形状建模】用 CadQuery 脚本生成复杂零件；交付时标注「CadQuery 自由形状」，2D 工程图交给 cad-convert。Generate 3D/2D CAD from a natural-language geometry request. Write CADQuery (OCCT) Python in script and assign the final Workplane/Shape/Assembly to result; the plugin exports STEP/STL/DXF/SVG and a PNG preview into the session workspace cad/ folder. Use for parts, brackets, enclosures, plates, holes/fillets, section drawings and BOM-ready CAD files. Every 3D result is checked before export: result must be a Workplane/Shape/Assembly with a valid BRep and non-zero volume, otherwise the tool fails with the check details instead of exporting a broken model.',
      parameters: {
        type: 'object',
        properties: {
          script: { type: 'string', description: 'Complete CADQuery Python source. cq, cadquery and exporters are pre-imported; assign the final model to result. Example: result = cq.Workplane("XY").box(60, 40, 20).faces(">Z").workplane().hole(10)' },
          name: { type: 'string', description: 'Output base name without extension (default model).' },
          formats: { type: 'array', items: { type: 'string', enum: ['step', 'stl', 'dxf', 'svg'] }, description: 'Requested formats. Default: all four; 3D results also get a PNG preview automatically. Use dxf/svg for 2D section drawings.' },
          summary: { type: 'string', description: 'One-line description of the part/drawing shown on the deliverable card.' },
          timeoutSeconds: { type: 'number', description: 'Optional timeout override in seconds (10-600).' },
        },
        required: ['script'],
        additionalProperties: false,
      },
    }

CADQUERY_TOOL_DEFINITIONS[TOOL_LOCAL] = {
      name: TOOL_LOCAL,
      description: '【混合策略】不使用 LLM/API 的本地参数化 CAD。按 plate / bracket / flange / shaft / hinge 模板生成 CadQuery，输出 STEP/STL/PNG。复杂自由形状仍用 cadquery_generate。',
      parameters: {
        type: 'object',
        properties: {
          kind: { type: 'string', enum: ['plate', 'bracket', 'flange', 'shaft', 'hinge'] },
          name: { type: 'string' },
          params: { type: 'object', description: 'plate(length,width,thickness,holes,fillet); bracket(length,width,height,thickness,holes); flange(outerDiameter,bore,thickness,boltCircle,boltDiameter,boltCount); shaft(segments); hinge(leafLength,leafWidth,thickness,gap,pinDiameter)' },
          formats: { type: 'array', items: { type: 'string', enum: ['step', 'stl', 'dxf', 'svg'] } },
          summary: { type: 'string' },
        },
        required: ['kind'],
        additionalProperties: false,
      },
    }

CADQUERY_TOOL_DEFINITIONS[TOOL_REFERENCE] = {
      name: TOOL_REFERENCE,
      description: 'Return a concise CADQuery (OCCT) cheat sheet with vetted examples for solids, plates, holes, fillets, sections (2D drawings) and assemblies. Call before writing a non-trivial CADQuery script.',
      parameters: { type: 'object', properties: {}, additionalProperties: false },
    }

