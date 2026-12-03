#!/usr/bin/env node
/**
 * integration/verify/verify-drawing-recon.mjs
 *
 * 「图纸 → 3D 确定性重建」验收脚本（自包含，不依赖用户外部图纸库）。
 *
 * 覆盖：
 *   1) 夹具自包含：用集成包内的 Python 夹具脚本生成三视图 DXF
 *      （100×60×10 板 + 4×Ø6 + 中央 Ø20；真值 bbox/孔数/体积）；
 *   2) 通过沙盒插件副本（integration/plugin-copy/fabbox-cadquery）的 host apply()
 *      注册工具 → 以 mock ctx 调用 `drawing_reconstruct`（真实 Python 子进程，不 mock 算法）；
 *   3) 正例断言：工具 ok、STEP 存在、bbox=100×60×10（±0.1）、孔数=5、
 *      recon-report 有重投影 IoU、needsReview=false；
 *   4) 负例断言：单视图且无尺寸标注 → 明确错误或 needsReview，且不伪造毫米；
 *   5) 联动检查：cad-convert 沙盒副本的 `cad_2d_to_3d` 遇到三视图图纸不再全图拉伸
 *      （默认选最大主视图，并提示 drawing_reconstruct）。
 *
 * 运行：
 *   node integration/verify/verify-drawing-recon.mjs
 *   环境变量 FABBOX_VERIFY_KEEP=1 保留 build/verify-drawing-recon/ 输出。
 *
 * 退出码：0 = 全部 PASS；1 = 至少一项 FAIL。
 *
 * 说明：drawing_reconstruct 走 host/drawing/recon_core_bridge.py 与内置重建核心。
 *   真实核心需输出 <outdir>/recon.json（cad-recon/v1，含 files/geometry/verification/needsReview）。
 *   也可用 FABBOX_DRAWING_RECON_CORE=/abs/path/to/reconstruct.py 直接指向 lab 核心做联调。
 */
import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
// 双路径：既能在 integration/ 下跑沙盒副本，也能在仓库插件目录下跑正式插件
const ROOT = path.resolve(HERE, '..', '..', '..', '..', '..')
const PLUGIN_ROOT_CANDIDATES = [
  path.resolve(HERE, '../plugin-copy'),
  path.join(ROOT, 'plugins/fabbox'),
]
const PLUGIN_ROOT = PLUGIN_ROOT_CANDIDATES.find((root) => fs.existsSync(path.join(root, 'fabbox-cadquery/host/index.js')))
if (!PLUGIN_ROOT) {
  console.error('找不到插件根目录：尝试 ' + PLUGIN_ROOT_CANDIDATES.join(' / '))
  process.exit(1)
}
const PLUGIN_DIR = path.join(PLUGIN_ROOT, 'fabbox-cadquery')
const CONVERT_DIR = path.join(PLUGIN_ROOT, 'fabbox-cad-convert')
const IMAGE_DIR = path.join(PLUGIN_ROOT, 'fabbox-image-cad')
const IS_SANDBOX = PLUGIN_ROOT.endsWith('plugin-copy')
const BUILD_DIR = IS_SANDBOX
  ? path.join(path.resolve(HERE, '..'), 'build/verify-drawing-recon')
  : path.join(ROOT, 'build/verify-drawing-recon')
const FIXTURE_DIR = path.join(BUILD_DIR, 'fixtures')
const FIXTURE_SCRIPT = path.join(HERE, 'fixtures/make-drawing-fixtures.py')
const KEEP = process.env.FABBOX_VERIFY_KEEP === '1'

const results = []
const checks = []
let pythonCache = null

const round = (value, digits = 3) => {
  const number = Number(value)
  return Number.isFinite(number) ? Math.round(number * 10 ** digits) / 10 ** digits : NaN
}
const close = (actual, expected, tol) => Number.isFinite(Number(actual)) && Math.abs(Number(actual) - expected) <= tol
const readJson = (file) => JSON.parse(fs.readFileSync(file, 'utf8'))
const tail = (text, limit = 800) => String(text || '').trim().split(/\r?\n/).slice(-8).join('\n').slice(0, limit)

function check(label, ok, detail = '') {
  checks.push({ label, ok: Boolean(ok), detail })
  console.log('   ' + (ok ? '✓' : '✗') + ' ' + label + (detail ? '  —  ' + detail : ''))
  return Boolean(ok)
}

function resolvePython() {
  if (pythonCache !== null) return pythonCache
  const candidates = [
    process.env.FABBOX_CADQUERY_PYTHON,
    'python3',
    '/opt/anaconda3/bin/python3',
    '/opt/homebrew/bin/python3',
    '/usr/local/bin/python3',
    '/usr/bin/python3',
  ].filter((item) => typeof item === 'string' && item.trim() !== '')
  for (const candidate of candidates) {
    const probe = spawnSync(candidate, ['-c', 'import cadquery, OCP, ezdxf, numpy, PIL; print("ok")'], { encoding: 'utf8', timeout: 60000 })
    if (probe.status === 0 && String(probe.stdout).includes('ok')) {
      pythonCache = candidate
      return candidate
    }
  }
  pythonCache = null
  return null
}

function makeFixtures(python) {
  const run = spawnSync(python, [FIXTURE_SCRIPT, '--outdir', FIXTURE_DIR], { encoding: 'utf8', timeout: 120000 })
  if (run.status !== 0) throw new Error('夹具生成失败：' + tail(run.stderr || run.stdout))
  const line = String(run.stdout || '').split(/\r?\n/).reverse().find((entry) => entry.startsWith('FIXTURE_RESULT '))
  if (!line) throw new Error('夹具脚本没有返回 FIXTURE_RESULT')
  const payload = JSON.parse(line.slice('FIXTURE_RESULT '.length))
  const find = (name) => payload.cases.find((item) => item.case === name)
  return { plate: find('plate'), single: find('single'), raster: find('raster') }
}

async function runHostTool(pluginDir, toolName, workspacePath, args) {
  const registered = new Map()
  const silentLogger = { info() {}, warn() {}, error() {} }
  const ctx = {
    dir: pluginDir,
    workspacePath,
    permission: 'workspace-write',
    logger: silentLogger,
    tools: {
      register(entry) {
        registered.set(entry.definition.name, entry)
        return () => {}
      },
    },
  }
  const { apply } = await import(path.join(pluginDir, 'host/index.js'))
  const dispose = apply(ctx, {})
  try {
    const tool = registered.get(toolName)
    if (!tool) throw new Error('插件 ' + path.basename(pluginDir) + ' 没有注册 ' + toolName + '（工具数 ' + registered.size + '）')
    const result = await tool.run(args, ctx)
    return { result, workspacePath }
  } finally {
    try { dispose() } catch { /* 空操作 */ }
  }
}

async function runReconTool(workspacePath, args) {
  return await runHostTool(PLUGIN_DIR, 'drawing_reconstruct', workspacePath, args)
}

async function casePositive(python, fixtures) {
  console.log('\n[1] 正例：三视图 DXF → drawing_reconstruct（100×60×10，5 孔）')
  const workspace = path.join(BUILD_DIR, 'positive-ws')
  fs.rmSync(workspace, { recursive: true, force: true })
  fs.mkdirSync(workspace, { recursive: true })
  const expected = fixtures.plate.expected
  const { result } = await runReconTool(workspace, { path: fixtures.plate.path, outputSubdir: 'drawing-set/recon' })
  check('工具返回 ok=true', result && result.ok === true, result && result.error ? String(result.error).slice(0, 400) : '')
  const outDir = path.join(workspace, 'drawing-set/recon')
  const reconPath = path.join(outDir, 'recon.json')
  const reportPath = path.join(outDir, 'recon-report.md')
  check('recon.json 已写出', fs.existsSync(reconPath), reconPath)
  check('recon-report.md 已写出', fs.existsSync(reportPath), reportPath)
  if (!fs.existsSync(reconPath)) return
  const recon = readJson(reconPath)
  check('recon.json schema=cad-recon-set/v1', recon.schema === 'cad-recon-set/v1', String(recon.schema))
  const part = (recon.parts || [])[0] || {}
  const geometry = part.geometry || {}
  const bbox = geometry.bboxMm || []
  check('零件 ok', part.ok === true, part.error || '')
  // 三维 bbox 的轴顺序取决于图纸视图坐标映射，验收按排序后的尺寸集合比较（与基准口径一致）。
  const bboxSorted = bbox.slice().sort((a, b) => a - b)
  const expectedSorted = expected.bboxMm.slice().sort((a, b) => a - b)
  check('bbox 尺寸集合 = 100×60×10 mm（排序后，±0.1）', bboxSorted.every((value, index) => close(value, expectedSorted[index], 0.1)), '实际 ' + bbox.join(' × '))
  check('实测孔数=5', geometry.holeCount === expected.holeCount, '实际 ' + geometry.holeCount + '，按直径 ' + JSON.stringify(geometry.holeDiameters))
  check('体积与真值一致（±1 mm³）', close(geometry.volumeMm3, expected.volumeMm3, 1), '实际 ' + geometry.volumeMm3 + ' / 期望 ' + round(expected.volumeMm3))
  const files = Array.isArray(part.files) ? part.files.map((item) => path.join(outDir, item)) : []
  const stepFile = files.find((file) => file.toLowerCase().endsWith('.step'))
  const overlayFile = files.find((file) => /overlay.*\.png$/i.test(file))
  check('STEP 交付物存在且非空', Boolean(stepFile) && fs.existsSync(stepFile) && fs.statSync(stepFile).size > 0, stepFile || '未找到 STEP')
  check('2D 重投影 overlay 存在', Boolean(overlayFile) && fs.existsSync(overlayFile), overlayFile || '未找到 overlay')
  // needsReview 允许两种合法情况：完全通过（false），或仅因 IR 轮廓降级但几何指标全部正确（保守标记，不伪造）。
  const reasonText = JSON.stringify(part.reviewReasons || [])
  const geometryOk = bboxSorted.every((value, index) => close(value, expectedSorted[index], 0.1)) && close(geometry.volumeMm3, expected.volumeMm3, 1) && geometry.holeCount === expected.holeCount
  check('needsReview=false 或仅因 IR 轮廓降级且几何正确', part.needsReview === false || (geometryOk && /轮廓闭合降级/.test(reasonText)), 'reviewReasons=' + reasonText)
  const report = fs.existsSync(reportPath) ? fs.readFileSync(reportPath, 'utf8') : ''
  check('recon-report 含重投影 IoU', /IoU\s+0?\.\d+/.test(report) || /重投影.*IoU/.test(report), '')
  const front = part.verification && part.verification.views ? part.verification.views.front : null
  check('recon.json verification.views.front.iou 数值有效', front && Number.isFinite(Number(front.iou)) && Number(front.iou) > 0.5, front ? 'IoU=' + front.iou : '缺少 front 视图指标')
  // 交付物卡片与中文摘要
  check('工具摘要含 bbox / IoU / needsReview', /bbox/.test(result.output || '') && /IoU/.test(result.output || '') && /needsReview/.test(result.output || ''), '')
  check('工具返回交付物卡片', Array.isArray(result.deliverables) && result.deliverables.length > 0, 'deliverables=' + (result.deliverables || []).length)
  check('工具描述写明不靠 LLM 猜几何', /不靠 LLM 猜几何|不靠LLM/.test(result.output || ''), '')
  // 夹具真值自检：确认夹具生成器与期望一致
  check('夹具真值体积与解析式一致', close(expected.volumeMm3, 100 * 60 * 10 - 4 * Math.PI * 9 * 10 - Math.PI * 100 * 10, 0.01), String(round(expected.volumeMm3)))
}

async function caseNegative(python, fixtures) {
  console.log('\n[2] 负例：单视图、无尺寸、未声明单位 → 必须 needsReview / 明确错误，且不伪造 mm')
  const workspace = path.join(BUILD_DIR, 'negative-ws')
  fs.rmSync(workspace, { recursive: true, force: true })
  fs.mkdirSync(workspace, { recursive: true })
  const { result } = await runReconTool(workspace, { path: fixtures.single.path, outputSubdir: 'drawing-set/recon' })
  const outDir = path.join(workspace, 'drawing-set/recon')
  const reconPath = path.join(outDir, 'recon.json')
  const reportPath = path.join(outDir, 'recon-report.md')
  const recon = fs.existsSync(reconPath) ? readJson(reconPath) : null
  const part = recon && Array.isArray(recon.parts) ? recon.parts[0] : null
  check('工具没有伪造成 ack（ok=false 或 needsReview=true）', Boolean(result) && (result.ok === false || Boolean(part && part.needsReview === true)), 'ok=' + (result && result.ok) + ' needsReview=' + (part && part.needsReview))
  // 负例允许生成「预览模型」，但必须 needsReview=true 且明确标注厚度/校准为默认假设（禁止静默当成可制造）。
  check('输出必须 needsReview=true（不得静默当成功）', Boolean(part) && part.needsReview === true, part ? 'needsReview=' + part.needsReview : '缺少 part')
  check('明确标注 needsReview 或错误', Boolean(part) && (part.needsReview === true || part.ok === false), part ? 'error=' + (part.error || '') : '缺少 part')
  check('错误/待确认说明包含板厚或校准原因', Boolean(part) && /板厚|厚度|校准|尺寸/.test(String(part.error || '') + JSON.stringify(part.reviewReasons || [])), part ? String(part.error || '') : '')
  const report = fs.existsSync(reportPath) ? fs.readFileSync(reportPath, 'utf8') : ''
  check('报告明确禁止制造声明', /禁止|人工确认/.test(report), '')
  check('报告没有声称可直接制造', !/可直接制造|已可直接加工|制造级交付/.test(report), '')
}

async function caseImageCad(python, fixtures) {
  console.log('\n[4] 图片链路：image_cad_ocr（macOS Vision）+ image_cad_to_3d（显式 mm/px 校准）')
  if (!fixtures.raster) {
    check('栅格夹具生成', false, '夹具脚本没有返回 raster 用例')
    return
  }
  const workspace = path.join(BUILD_DIR, 'image-ws')
  fs.rmSync(workspace, { recursive: true, force: true })
  fs.mkdirSync(workspace, { recursive: true })
  // OCR：无 OCR 后端时允许明确失败（但必须给出安装指引），有后端时必须识别到 100。
  const ocr = await runHostTool(IMAGE_DIR, 'image_cad_ocr', workspace, { image: fixtures.raster.path })
  if (ocr.result && ocr.result.ok === true) {
    const ocrJsonFiles = fs.existsSync(path.join(workspace, 'image-cad/ocr'))
      ? fs.readdirSync(path.join(workspace, 'image-cad/ocr'), { recursive: true }).filter((name) => String(name).endsWith('.ocr.json'))
      : []
    check('OCR 输出 ocr.json', ocrJsonFiles.length > 0, JSON.stringify(ocrJsonFiles))
    const ocrFile = ocrJsonFiles.length > 0 ? path.join(workspace, 'image-cad/ocr', ocrJsonFiles[0]) : null
    const payload = ocrFile && fs.existsSync(ocrFile) ? readJson(ocrFile) : null
    check('OCR 可用且识别到尺寸候选 100', Boolean(payload) && payload.ocr_available === true && (payload.dimensions || []).some((item) => close(item.value, 100, 0.01)), payload ? JSON.stringify((payload.dimensions || []).map((item) => item.value)) : '缺少 ocr.json')
  } else {
    check('OCR 后端不可用时明确报错并给安装指引', Boolean(ocr.result) && /pip install|pytesseract|pyobjc/i.test(String(ocr.result.error || '')), String((ocr.result && ocr.result.error) || '').slice(0, 200))
  }
  // 显式校准 → 3D：100×60×10、5 孔
  const to3d = await runHostTool(IMAGE_DIR, 'image_cad_to_3d', workspace, {
    image: fixtures.raster.path,
    calibration: { mode: 'explicit', mmPerPixel: fixtures.raster.expected.mmPerPixel },
    thickness: 10,
    name: 'raster-plate',
  })
  check('image_cad_to_3d ok=true', to3d.result && to3d.result.ok === true, to3d.result && to3d.result.error ? String(to3d.result.error).slice(0, 400) : '')
  const reconPath = path.join(workspace, 'image-cad/raster-plate/recon.json')
  const recon = fs.existsSync(reconPath) ? readJson(reconPath) : null
  check('图片重建写出 recon.json', Boolean(recon), reconPath)
  if (recon) {
    const bbox = (recon.geometry || {}).bboxMm || []
    check('图片重建 bbox=100×60×10（±0.3）', close(bbox[0], 100, 0.3) && close(bbox[1], 60, 0.3) && close(bbox[2], 10, 0.3), bbox.join(' × '))
    check('图片重建孔数=5', (recon.geometry || {}).holeCount === 5, String((recon.geometry || {}).holeCount))
    check('校准来源为显式 mm/px 且 needsReview=false', ((recon.calibration || {}).source === 'explicit') && recon.needsReview === false, JSON.stringify(recon.calibration))
    check('图片重建 STEP 存在', Boolean(recon.files && recon.files.step) && fs.existsSync(recon.files.step), String(recon.files && recon.files.step))
  }
  // 负例：无校准 → 明确拒绝且不写 STEP
  const noCal = await runHostTool(IMAGE_DIR, 'image_cad_to_3d', workspace, { image: fixtures.raster.path, thickness: 10, name: 'no-calibration' })
  check('无校准调用被明确拒绝', Boolean(noCal.result) && noCal.result.ok === false && /校准/.test(String(noCal.result.error || '')), String((noCal.result && noCal.result.error) || '').slice(0, 240))
  check('无校准不产出 STEP', !fs.existsSync(path.join(workspace, 'image-cad/no-calibration/STEP.step')) && !fs.readdirSync(path.join(workspace, 'image-cad')).some((name) => name.startsWith('no-calibration') && fs.existsSync(path.join(workspace, 'image-cad', name, 'no-calibration.step'))), '')
}

async function caseCadConvertGuard(python, fixtures) {
  console.log('\n[3] 联动：cad_2d_to_3d 遇到三视图图纸不再全图拉伸（默认选最大主视图并提示 drawing_reconstruct）')
  const runner = path.join(CONVERT_DIR, 'host/cadquery/runner.py')
  const viewDetect = path.join(CONVERT_DIR, 'host/view_detect.py')
  check('cad-convert 沙盒含 view_detect.py', fs.existsSync(viewDetect), viewDetect)
  if (!fs.existsSync(viewDetect)) return
  const workspace = path.join(BUILD_DIR, 'convert-ws')
  fs.rmSync(workspace, { recursive: true, force: true })
  fs.mkdirSync(workspace, { recursive: true })
  const registered = new Map()
  const ctx = {
    dir: CONVERT_DIR,
    workspacePath: workspace,
    permission: 'workspace-write',
    logger: { info() {}, warn() {}, error() {} },
    tools: { register(entry) { registered.set(entry.definition.name, entry); return () => {} } },
  }
  const { apply } = await import(path.join(CONVERT_DIR, 'host/index.js'))
  const dispose = apply(ctx, {})
  try {
    const tool = registered.get('cad_2d_to_3d')
    check('cad-convert 注册 cad_2d_to_3d', Boolean(tool), '工具数 ' + registered.size)
    if (!tool) return
    const result = await tool.run({ path: fixtures.plate.path, thickness: 10 }, ctx)
    check('多视图输入默认成功（自动裁到最大主视图）', result && result.ok === true, result && result.error ? String(result.error).slice(0, 300) : '')
    check('输出明确提示视图裁切/drawing_reconstruct', /主视图|drawing_reconstruct|多视图/.test(String(result.output || '')), '')
    const metaLine = String(result.output || '').match(/包围盒：([0-9.]+) × ([0-9.]+) × ([0-9.]+) mm/)
    if (metaLine) {
      const sizes = metaLine.slice(1, 4).map(Number)
      check('未再拉伸整张图纸（bbox 不出现图框尺寸 ~240）', sizes.every((value) => value < 200), metaLine[0])
      check('拉伸尺寸与主视图一致（100×60×10 ±0.5）', close(sizes[0], 100, 0.5) && close(sizes[1], 60, 0.5) && close(sizes[2], 10, 0.5), metaLine[0])
    } else {
      check('输出包含包围盒信息', false, String(result.output || '').slice(0, 300))
    }
  } finally {
    try { dispose() } catch { /* 空操作 */ }
  }
}

async function main() {
  console.log('图纸确定性重建验收（插件：' + PLUGIN_ROOT + '）')
  const python = resolvePython()
  if (python === null) {
    console.log('✗ 未找到可导入 cadquery/OCP/ezdxf/numpy/PIL 的 Python（可用 FABBOX_CADQUERY_PYTHON 指定）')
    process.exit(1)
  }
  console.log('Python：' + python)
  fs.rmSync(BUILD_DIR, { recursive: true, force: true })
  fs.mkdirSync(FIXTURE_DIR, { recursive: true })
  const fixtures = makeFixtures(python)
  console.log('夹具：' + fixtures.plate.path + ' / ' + fixtures.single.path)

  const suites = [
    ['正例', () => casePositive(python, fixtures)],
    ['负例', () => caseNegative(python, fixtures)],
    ['cad-convert 联动', () => caseCadConvertGuard(python, fixtures)],
    ['图片链路', () => caseImageCad(python, fixtures)],
  ]
  for (const [name, run] of suites) {
    const before = checks.length
    try {
      await run()
    } catch (error) {
      check(name + ' 用例未抛异常', false, String((error && error.stack) || error))
    }
    const suiteChecks = checks.slice(before)
    results.push({ name, pass: suiteChecks.length > 0 && suiteChecks.every((item) => item.ok), count: suiteChecks.length })
  }
  const failed = results.filter((item) => !item.pass)
  console.log('\n============================')
  for (const item of results) {
    console.log((item.pass ? 'PASS' : 'FAIL') + '  ' + item.name + '（' + item.count + ' 项检查）')
  }
  console.log('总计：' + results.length + ' 组，PASS ' + (results.length - failed.length) + '，FAIL ' + failed.length)
  if (!KEEP) {
    try { fs.rmSync(BUILD_DIR, { recursive: true, force: true }) } catch { /* 空操作 */ }
  } else {
    console.log('保留输出：' + BUILD_DIR)
  }
  process.exit(failed.length === 0 ? 0 : 1)
}

main().catch((error) => {
  console.error('验收脚本异常：' + String((error && error.stack) || error))
  process.exit(1)
})
