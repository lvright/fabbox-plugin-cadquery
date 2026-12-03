#!/usr/bin/env node
/**
 * plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-image-to-cad.mjs
 *
 * 「图片 → CAD」端到端回归（真实 image 插件工具链 + 真实 Python，几何不 mock）。
 *
 * 链路（全部由 fabbox-image-cad 插件 host 注册的真实工具执行，不依赖任何已删除的内核 / CLI）：
 *   合成工程图 fixture（cv2 绘制，白底黑线，已知真值）
 *     → image_cad_analyze          图像 → 线框 / 圆 / 闭合轮廓（analysis.json + Canny 边缘图）
 *     → image_cad_sketch_features  毫米校准（widthMm=80）+ 圆校验 → features.json（孔数 / 直径 / 圆心）
 *     → image_cad_to_3d            显式 mm/px 校准 + 板厚 → STEP / STL / PNG + recon.json（bbox / 体积 / 孔数）
 *   附加回归：
 *     · 未毫米校准：sketch_features 必须 calibrated=false 且明确「禁止用于制造」，不伪造毫米；
 *     · 多视图厚度：俯视图 + 前视图（80×3 @0.5 mm/px）→ sketch_features 按侧视图推断厚度 ≈ 3 mm；
 *     · 无校准调用 image_cad_to_3d 必须被显式拒绝（不生成毫米几何）。
 *
 * 合成图真值（mm）：
 *   板 80 × 50 × 3；2 × Ø6 通孔（局部坐标 (20,25)、(60,25)）；中心 Ø18 通孔 (40,25)。
 *   俯视图 mmPerPixel = 0.25（4 px/mm）：画布 520×400 px，板墨迹外轮廓 320×200 px；
 *   Ø6 → r=12 px，Ø18 → r=36 px，线宽 2 px。
 *   前视图独立比例 0.5 mm/px：墨迹外轮廓 160×6 px = 80 × 3 mm（用于多视图厚度推断）。
 *   图像参数沿用旧回归的实测调参（画布尺寸影响 HoughCircles 的 minDist / maxRadius，勿随意改）。
 *
 * 工具调用方式：动态 import 插件 host 的 apply(ctx, config)，用 mock ctx 的 tools.register 收集真实
 * 工具定义，再执行 tool.run(args, ctx)；参数、Python 子进程、几何算法全部走插件自身实现。
 *
 * 运行：
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-image-to-cad.mjs                      # 复用 build/ 下已有 fixture
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-image-to-cad.mjs --regen              # 强制重画 fixture
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-image-to-cad.mjs --python=<path>      # 指定 Python 解释器
 *   FABBOX_IMAGE_CAD_PYTHON=<path> node plugins/fabbox/fabbox-cadquery/benchmark/verify/...           # 同上（插件本身也认这个变量）
 *
 * 退出码约定（脚本输出里同样标注）：
 *   0 = 全部 PASS；
 *   1 = 环境齐全、链路已执行，但有断言 FAIL（真实回归失败）；
 *   2 = 环境缺依赖 / 无法执行（Python 缺少 cadquery / OCP / ezdxf / opencv(cv2) / numpy / Pillow，
 *       或 fixture 无法生成、插件 host 无法加载等），明确 SKIP，不产生「通过」结论。
 *
 * 产物：build/verify-image-cad/（fixture、analysis.json、features.json、STEP/STL/PNG、recon.json），
 * 全部可再生成；需要清理时执行 `pnpm run clean:build` 或直接删除 build/verify-image-cad/。
 */
import fs from 'node:fs'
import fsp from 'node:fs/promises'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'

const ROOT = path.resolve(import.meta.dirname, '..', '..', '..', '..', '..')
const IMAGE_PLUGIN_DIR = path.join(ROOT, 'plugins/fabbox/fabbox-image-cad')
const BUILD_DIR = path.join(ROOT, 'build/verify-image-cad')
const FIXTURE_DIR = path.join(BUILD_DIR, 'fixtures')
const WORKSPACE = path.join(BUILD_DIR, 'workspace')
const MAIN_IMAGE = path.join(FIXTURE_DIR, 'image-cad-plate-top-80x50.png')
const FRONT_IMAGE = path.join(FIXTURE_DIR, 'image-cad-plate-front-80x3.png')
const FIXTURE_SCRIPT = path.join(FIXTURE_DIR, 'make-fixtures.py')
const DEP_PROBE_SCRIPT = path.join(BUILD_DIR, 'probe-python-deps.py')

const EXIT_PASS = 0
const EXIT_FAIL = 1
const EXIT_ENV = 2

/** 合成图已知真值（与 DRAWING_PY 里的像素参数一一对应）。 */
const TRUTH = {
  mmPerPixel: 0.25,
  canvas: { width: 520, height: 400 },
  contourPx: { width: 320, height: 200 },
  plateMm: { x: 80, y: 50, z: 3 },
  holes: [
    { diameter: 6, center: [20, 25] },
    { diameter: 6, center: [60, 25] },
    { diameter: 18, center: [40, 25] },
  ],
  front: {
    canvas: { width: 360, height: 140 },
    contourPx: { width: 160, height: 6 },
    mmPerPixel: 0.5,
    knownWidthMm: 80,
    truthThicknessMm: 3,
  },
}
// 解析体积：板体积 - 三个通孔（2×r=3 mm、1×r=9 mm，板厚 3 mm）。
const TRUTH_VOLUME_MM3 = TRUTH.plateMm.x * TRUTH.plateMm.y * TRUTH.plateMm.z
  - (2 * Math.PI * 3 ** 2 + Math.PI * 9 ** 2) * TRUTH.plateMm.z

const BBOX_PERCENT = 0.01
const DIAMETER_TOL = 0.8
const CENTER_TOL = 1.5
const VOLUME_PERCENT = 0.02

const REQUIRED_PYTHON_MODULES = ['cadquery', 'OCP', 'ezdxf', 'cv2', 'numpy', 'PIL']
const PYTHON_INSTALL_HINT = 'python -m pip install cadquery ezdxf opencv-python-headless numpy pillow'

const argv = process.argv.slice(2)
const ARG_PYTHON = (argv.find((item) => item.startsWith('--python=')) || '').slice('--python='.length)
const REGEN = argv.includes('--regen')

const results = []

/** 只画验收需要的两张图：干净俯视图与 80×3 前视图。参数与旧回归一致（HoughCircles 对画布尺寸敏感）。 */
const DRAWING_PY = String.raw`import sys

import cv2
import numpy as np

main_out, front_out = sys.argv[1], sys.argv[2]
font = cv2.FONT_HERSHEY_SIMPLEX

# 俯视图：520x400 画布，板 320x200 px = 80x50 mm @ 0.25 mm/px（墨迹外轮廓 (99,99)-(419,299)）。
canvas = np.full((400, 520, 3), 255, np.uint8)
cv2.rectangle(canvas, (100, 100), (418, 298), (0, 0, 0), 2)
for cx in (180, 340):                                   # 2 x dia6，r=12 px（3 mm）
    cv2.circle(canvas, (cx, 200), 12, (0, 0, 0), 2)
cv2.circle(canvas, (260, 200), 36, (0, 0, 0), 2)        # 中心 dia18，r=36 px（9 mm）
cv2.putText(canvas, '80', (238, 360), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
cv2.putText(canvas, '50', (20, 205), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
cv2.putText(canvas, '2x Dia 6', (120, 388), font, 0.7, (0, 0, 0), 2, cv2.LINE_AA)
cv2.putText(canvas, 'Dia 18', (440, 340), font, 0.7, (0, 0, 0), 2, cv2.LINE_AA)
if not cv2.imwrite(main_out, canvas):
    raise SystemExit('imwrite failed: ' + main_out)

# 前视图：80 x 3 板，独立比例 0.5 mm/px -> 160 x 6 px 墨迹外框。
front = np.full((140, 360, 3), 255, np.uint8)
cv2.rectangle(front, (60, 40), (218, 44), (0, 0, 0), 2)
cv2.putText(front, '80', (118, 100), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
cv2.putText(front, '3', (250, 54), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
if not cv2.imwrite(front_out, front):
    raise SystemExit('imwrite failed: ' + front_out)

print('FIXTURES_OK ' + main_out + ' | ' + front_out)
`

const DEP_PROBE_PY = String.raw`import json

MODULES = ["cadquery", "OCP", "ezdxf", "cv2", "numpy", "PIL"]
missing = []
for name in MODULES:
    try:
        __import__(name)
    except Exception:
        missing.append(name)
print("IMAGE_CAD_DEPS " + json.dumps({"missing": missing}))
`

const fmt = (value, digits = 3) => {
  const number = Number(value)
  if (!Number.isFinite(number)) return String(value)
  return String(Math.round(number * 10 ** digits) / 10 ** digits)
}
const close = (actual, expected, tol) => Number.isFinite(Number(actual)) && Math.abs(Number(actual) - expected) <= tol
const percent = (actual, expected, ratio) => close(actual, expected, Math.abs(expected) * ratio)
const tail = (text, limit = 700) => String(text || '').trim().split(/\r?\n/).slice(-8).join('\n').slice(0, limit)
const readJson = (file) => JSON.parse(fs.readFileSync(file, 'utf8'))
const fileInfo = (file) => {
  try {
    const stat = fs.statSync(file)
    return { exists: stat.isFile(), bytes: stat.size }
  } catch {
    return { exists: false, bytes: 0 }
  }
}
const pngSize = (file) => {
  try {
    const buffer = fs.readFileSync(file)
    if (buffer.length < 24 || buffer.toString('ascii', 1, 4) !== 'PNG') return null
    return { width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20) }
  } catch {
    return null
  }
}
const rel = (file) => (file.startsWith(ROOT) ? path.relative(ROOT, file) : file)

function banner() {
  console.log('图片 → CAD 回归（真实 image 插件：image_cad_analyze → image_cad_sketch_features → image_cad_to_3d）')
  console.log('仓库：' + ROOT)
  console.log('真值：板 ' + TRUTH.plateMm.x + ' × ' + TRUTH.plateMm.y + ' × ' + TRUTH.plateMm.z + ' mm；' +
    TRUTH.holes.map((hole) => 'Ø' + hole.diameter + '@(' + hole.center.join(',') + ')').join('、') +
    '；俯视图 ' + TRUTH.mmPerPixel + ' mm/px（轮廓 ' + TRUTH.contourPx.width + '×' + TRUTH.contourPx.height + ' px）')
  console.log('退出码约定：0 = 全部通过；1 = 断言失败；2 = 环境缺依赖（SKIP，不产生通过结论）')
  console.log('产物目录：' + rel(BUILD_DIR))
}

/** 探测单个解释器：返回缺失的 Python 模块；解释器本身不可用时 missing=null。 */
function probePython(candidate) {
  const run = spawnSync(candidate, [DEP_PROBE_SCRIPT], { encoding: 'utf8', timeout: 120000, windowsHide: true })
  if (run.error || run.status !== 0) {
    return { candidate, ok: false, missing: null, detail: tail(run.stderr || String(run.error || ''), 200) }
  }
  const line = String(run.stdout || '').split(/\r?\n/).map((item) => item.trim()).find((item) => item.startsWith('IMAGE_CAD_DEPS '))
  if (!line) return { candidate, ok: false, missing: null, detail: '探测脚本没有返回 IMAGE_CAD_DEPS' }
  let missing = []
  try {
    missing = JSON.parse(line.slice('IMAGE_CAD_DEPS '.length)).missing || []
  } catch {
    return { candidate, ok: false, missing: null, detail: '探测结果不是合法 JSON：' + line.slice(0, 200) }
  }
  return { candidate, ok: missing.length === 0, missing, detail: '' }
}

function pythonCandidates() {
  const candidates = [
    ARG_PYTHON.trim(),
    String(process.env.FABBOX_IMAGE_CAD_PYTHON || '').trim(),
    String(process.env.FABBOX_CADQUERY_PYTHON || '').trim(),
    'python3',
    'python',
    '/opt/anaconda3/bin/python3',
    '/opt/homebrew/bin/python3',
    '/usr/local/bin/python3',
    '/usr/bin/python3',
  ]
  return Array.from(new Set(candidates.filter((item) => item !== '')))
}

/** 找到同时具备 cadquery/OCP/ezdxf/opencv/numpy/Pillow 的解释器；找不到时返回全部探测记录。 */
function resolvePython() {
  const attempts = []
  for (const candidate of pythonCandidates()) {
    const attempt = probePython(candidate)
    attempts.push(attempt)
    if (attempt.ok) return { python: candidate, attempts }
  }
  return { python: null, attempts }
}

function printEnvironmentSkip(attempts) {
  console.log('')
  console.log('✗ 环境缺依赖：SKIP（退出码 ' + EXIT_ENV + '），不产生通过结论。')
  console.log('  探测解释器：')
  for (const attempt of attempts) {
    const detail = attempt.missing === null
      ? '无法启动' + (attempt.detail ? '（' + attempt.detail.replace(/\n/g, ' ') + '）' : '')
      : attempt.missing.length === 0 ? '依赖齐全' : '缺 ' + attempt.missing.join('、')
    console.log('    - ' + attempt.candidate + ' → ' + detail)
  }
  console.log('  链路需要：cadquery + OCP（STEP/STL 实体）、ezdxf（analysis 写 DXF）、' +
    'opencv(cv2)（线框/轮廓/圆检测）、numpy、Pillow（叠图）。')
  console.log('  修复：' + PYTHON_INSTALL_HINT)
  console.log('  或指定解释器：FABBOX_IMAGE_CAD_PYTHON=C:\\path\\to\\python.exe node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-image-to-cad.mjs')
  console.log('  （也可用 --python=<path> 传入。）')
}

/** 生成或复用 fixture；返回错误信息时该步骤 FAIL。 */
function ensureFixtures(python) {
  fs.mkdirSync(FIXTURE_DIR, { recursive: true })
  const mainInfo = fileInfo(MAIN_IMAGE)
  const frontInfo = fileInfo(FRONT_IMAGE)
  const mainSize = mainInfo.exists ? pngSize(MAIN_IMAGE) : null
  const frontSize = frontInfo.exists ? pngSize(FRONT_IMAGE) : null
  const reusable = !REGEN
    && mainInfo.bytes > 0 && frontInfo.bytes > 0
    && mainSize && mainSize.width === TRUTH.canvas.width && mainSize.height === TRUTH.canvas.height
    && frontSize && frontSize.width === TRUTH.front.canvas.width && frontSize.height === TRUTH.front.canvas.height
  if (reusable) return { ok: true, generated: false }
  fs.writeFileSync(FIXTURE_SCRIPT, DRAWING_PY, 'utf8')
  const run = spawnSync(python, [FIXTURE_SCRIPT, MAIN_IMAGE, FRONT_IMAGE], { encoding: 'utf8', timeout: 120000, windowsHide: true })
  if (run.status !== 0) return { ok: false, generated: true, error: tail(run.stderr || run.stdout, 500) }
  return { ok: true, generated: true }
}

/** 用 mock ctx 调用真实插件 host：apply(ctx, config) 注册工具，返回真实工具表。 */
function createHostContext() {
  const registered = new Map()
  const logs = []
  const record = (level) => (message, meta) => { logs.push({ level, message: String(message || ''), meta }) }
  const ctx = {
    dir: IMAGE_PLUGIN_DIR,
    workspacePath: WORKSPACE,
    permission: 'workspace-write',
    logger: { info: record('info'), warn: record('warn'), error: record('error') },
    onPhase() {},
    tools: {
      register(entry) {
        if (entry && entry.definition && entry.definition.name) registered.set(entry.definition.name, entry)
        return () => {}
      },
    },
  }
  return { ctx, registered, logs }
}

/** 断言框架：每步收集检查项，任意 FAIL 即该步 FAIL。 */
async function runStep(id, title, fn) {
  const checksList = []
  const notes = []
  const api = {
    check(label, ok, detail = '') {
      checksList.push({ ok: Boolean(ok), label, detail })
      return Boolean(ok)
    },
    close(label, actual, expected, tol) {
      const ok = close(actual, expected, tol)
      checksList.push({ ok, label, detail: '实际 ' + fmt(actual) + ' / 期望 ' + fmt(expected) + ' / 容差 ±' + fmt(tol) })
      return ok
    },
    percent(label, actual, expected, ratio) {
      const ok = percent(actual, expected, ratio)
      checksList.push({ ok, label, detail: '实际 ' + fmt(actual) + ' / 期望 ' + fmt(expected) + ' / 容差 ' + fmt(ratio * 100) + '%' })
      return ok
    },
    file(label, file) {
      const info = fileInfo(file)
      const ok = info.exists && info.bytes > 0
      checksList.push({ ok, label, detail: rel(file) + ' bytes=' + info.bytes })
      return ok
    },
    image(label, file, width, height) {
      const size = pngSize(file)
      const ok = Boolean(size) && size.width === width && size.height === height
      checksList.push({ ok, label, detail: (size ? size.width + '×' + size.height : '不是合法 PNG') + '（期望 ' + width + '×' + height + '）' })
      return ok
    },
    note(text) {
      notes.push(String(text))
    },
  }
  try {
    await fn(api)
  } catch (error) {
    checksList.push({ ok: false, label: '步骤执行未抛异常', detail: String((error && error.stack) || error).slice(0, 1200) })
  }
  const pass = checksList.length > 0 && checksList.every((item) => item.ok)
  results.push({ id, title, pass, checks: checksList, notes })
  console.log('')
  console.log('[' + (pass ? 'PASS' : 'FAIL') + '] ' + id + ') ' + title)
  for (const check of checksList) console.log('   ' + (check.ok ? '✓' : '✗') + ' ' + check.label + (check.detail ? '  —  ' + check.detail : ''))
  for (const note of notes) console.log('   · ' + note)
  return pass
}

async function main() {
  banner()
  fs.mkdirSync(BUILD_DIR, { recursive: true })
  fs.writeFileSync(DEP_PROBE_SCRIPT, DEP_PROBE_PY, 'utf8')

  const environment = resolvePython()
  if (!environment.python) {
    printEnvironmentSkip(environment.attempts)
    return EXIT_ENV
  }
  const python = environment.python
  console.log('[环境] Python：' + python + '（cadquery / OCP / ezdxf / cv2 / numpy / PIL 齐全）')

  // 每次运行重建工作区，避免上一轮产物让断言“假通过”。
  fs.rmSync(WORKSPACE, { recursive: true, force: true })
  fs.mkdirSync(WORKSPACE, { recursive: true })

  let applyImageCad = null
  try {
    const module = await import(pathToFileURL(path.join(IMAGE_PLUGIN_DIR, 'host/index.js')).href)
    applyImageCad = module.apply || (module.default && module.default.apply) || null
  } catch (error) {
    console.log('')
    console.log('✗ FAIL（退出码 ' + EXIT_FAIL + '）：无法加载 image 插件 host：' + String((error && error.stack) || error))
    return EXIT_FAIL
  }
  if (typeof applyImageCad !== 'function') {
    console.log('')
    console.log('✗ FAIL（退出码 ' + EXIT_FAIL + '）：image 插件 host 没有导出 apply(ctx, config)')
    return EXIT_FAIL
  }

  const { ctx, registered, logs } = createHostContext()
  const dispose = applyImageCad(ctx, { pythonPath: python, timeoutSeconds: 300 })
  const startedAt = Date.now()
  const callTool = async (name, args) => {
    const tool = registered.get(name)
    if (!tool) throw new Error('image 插件 host 没有注册工具 ' + name + '（已注册：' + Array.from(registered.keys()).join('、') + '）')
    return await tool.run(args, ctx)
  }

  try {
    const topProject = 'image-cad/drawing-plate'
    const topAnalysisPath = path.join(WORKSPACE, topProject, 'analysis', 'analysis.json')
    const topAnalysisDir = path.dirname(topAnalysisPath)
    const topFeaturesPath = path.join(topAnalysisDir, 'features.json')

    await runStep(1, '合成工程图 fixture 与插件真实工具注册（无 mock 几何）', async (api) => {
      const fixtures = ensureFixtures(python)
      api.check('fixture 生成/复用成功', fixtures.ok, fixtures.error || (fixtures.generated ? '本次重新生成' : '复用已有文件'))
      api.image('俯视图 PNG = ' + TRUTH.canvas.width + '×' + TRUTH.canvas.height, MAIN_IMAGE, TRUTH.canvas.width, TRUTH.canvas.height)
      api.image('前视图 PNG = ' + TRUTH.front.canvas.width + '×' + TRUTH.front.canvas.height, FRONT_IMAGE, TRUTH.front.canvas.width, TRUTH.front.canvas.height)
      for (const name of ['image_cad_analyze', 'image_cad_sketch_features', 'image_cad_to_3d']) {
        api.check('插件 host 注册 ' + name, registered.has(name))
      }
      api.note('真值：板 80 × 50 × 3 mm；2 × Ø6 @(20,25)/(60,25)；中心 Ø18 @(40,25)；俯视图 0.25 mm/px。')
      api.note('前视图 160×6 px @ 0.5 mm/px = 80 × 3 mm（多视图厚度回归用）。')
    })

    await runStep(2, 'image_cad_analyze：俯视图 → 线框 / 圆 / 闭合轮廓（analysis.json）', async (api) => {
      const result = await callTool('image_cad_analyze', { image: MAIN_IMAGE, name: 'drawing-plate' })
      api.check('工具返回 ok=true', Boolean(result && result.ok), (result && result.error) || '')
      if (!result || !result.ok) return
      api.file('analysis.json 已写出', topAnalysisPath)
      const analysis = fs.existsSync(topAnalysisPath) ? readJson(topAnalysisPath) : null
      api.check('analysis.json 含 views[0]', Boolean(analysis && analysis.views && analysis.views[0]))
      const view = analysis && analysis.views ? analysis.views[0] : null
      if (!view) return
      api.check('视图像素尺寸 = ' + TRUTH.canvas.width + '×' + TRUTH.canvas.height,
        Number(view.width) === TRUTH.canvas.width && Number(view.height) === TRUTH.canvas.height,
        String(view.width) + '×' + String(view.height))
      const circles = Array.isArray(view.circles) ? view.circles : []
      api.check('Hough 圆检测 >= 3（2×Ø6 + 中心 Ø18）', circles.length >= 3, '实际 ' + circles.length + ' 个：' +
        JSON.stringify(circles.slice(0, 8).map((circle) => [circle.cx, circle.cy, circle.r])))
      const contours = Array.isArray(view.contours) ? view.contours.slice().sort((a, b) => Number(b.area || 0) - Number(a.area || 0)) : []
      api.check('闭合轮廓 >= 1', contours.length >= 1, '实际 ' + contours.length)
      if (contours.length > 0) {
        const points = contours[0].points || []
        const xs = points.map((point) => Number(point[0]))
        const ys = points.map((point) => Number(point[1]))
        const widthPx = Math.max(...xs) - Math.min(...xs)
        const heightPx = Math.max(...ys) - Math.min(...ys)
        api.check('最大轮廓像素包围盒 ≈ ' + TRUTH.contourPx.width + '×' + TRUTH.contourPx.height + ' px',
          close(widthPx, TRUTH.contourPx.width, 3) && close(heightPx, TRUTH.contourPx.height, 3), fmt(widthPx) + '×' + fmt(heightPx) + ' px')
      }
      const cannyFile = view.canny ? path.join(topAnalysisDir, view.canny) : ''
      api.file('Canny 边缘图（供圆周边缘支撑校验）已写出', cannyFile)
      const match = String(result.output || '').match(/线段：(\d+)，圆：(\d+)，闭合轮廓：(\d+)/)
      api.check('工具输出报告线段/圆/轮廓数量', Boolean(match), match ? match[0] : tail(result.output, 300))
      api.note('像素坐标不是毫米；毫米校准在下一步 widthMm=80 显式给出。')
    })

    await runStep(3, 'image_cad_sketch_features：毫米校准 + 圆校验 → 孔数 / 直径 / 圆心（features.json）', async (api) => {
      const result = await callTool('image_cad_sketch_features', {
        analysis: topAnalysisPath, partName: 'image-plate', widthMm: TRUTH.plateMm.x, thickness: TRUTH.plateMm.z,
      })
      api.check('工具返回 ok=true', Boolean(result && result.ok), (result && result.error) || '')
      if (!result || !result.ok) return
      api.file('features.json 已写出', topFeaturesPath)
      const featuresDoc = fs.existsSync(topFeaturesPath) ? readJson(topFeaturesPath) : null
      api.check('features.json 存在', Boolean(featuresDoc))
      if (!featuresDoc) return
      api.check('calibrated=true（毫米校准生效）', featuresDoc.calibrated === true, 'calibrated=' + featuresDoc.calibrated)
      api.close('mmPerPixel ≈ ' + TRUTH.mmPerPixel + '（' + TRUTH.plateMm.x + ' mm / ' + TRUTH.contourPx.width + ' px）',
        featuresDoc.mmPerPixel, TRUTH.mmPerPixel, 0.005)
      const dimensions = (featuresDoc.part && featuresDoc.part.dimensions) || {}
      api.percent('dimensions.x ≈ 80 mm', dimensions.x, TRUTH.plateMm.x, BBOX_PERCENT)
      api.percent('dimensions.y ≈ 50 mm', dimensions.y, TRUTH.plateMm.y, BBOX_PERCENT)
      api.close('dimensions.z = 3 mm（显式板厚）', dimensions.z, TRUTH.plateMm.z, 1e-6)
      const features = (featuresDoc.part && Array.isArray(featuresDoc.part.features)) ? featuresDoc.part.features : []
      const extrude = features.find((feature) => feature && feature.op === 'extrude')
      api.check('含 extrude 基础特征', Boolean(extrude), extrude ? 'profile ' + (extrude.profile || []).length + ' 点，height ' + fmt(extrude.height) : '未找到')
      if (extrude && Array.isArray(extrude.profile)) {
        const xs = extrude.profile.map((point) => Number(point[0]))
        const ys = extrude.profile.map((point) => Number(point[1]))
        api.percent('拉伸轮廓宽度 ≈ 80 mm', Math.max(...xs) - Math.min(...xs), TRUTH.plateMm.x, BBOX_PERCENT)
        api.percent('拉伸轮廓高度 ≈ 50 mm', Math.max(...ys) - Math.min(...ys), TRUTH.plateMm.y, BBOX_PERCENT)
      }
      const filter = featuresDoc.circleFilter || {}
      api.check('圆校验开启圆周边缘支撑（Canny 采样）', filter.edgeChecked === true, 'edgeChecked=' + filter.edgeChecked)
      api.check('圆校验保留孔 = 3（过滤尺寸线/引线假圆）', Number(filter.kept) === TRUTH.holes.length,
        '分析圆 ' + filter.inputCircles + '，板内 ' + filter.insideProfileCircles + '，保留 ' + filter.kept +
        '，过滤 ' + ((filter.dropped || []).length))
      const holes = features.filter((feature) => feature && feature.op === 'hole')
      const usedHoleIndexes = new Set()
      api.check('孔数量 = 3（2×Ø6 + 中心 Ø18）', holes.length === TRUTH.holes.length, '实际 ' + holes.length + ' 个')
      const diameters = holes.map((hole) => Number(hole.diameter)).sort((a, b) => a - b)
      const expectedDiameters = TRUTH.holes.map((hole) => hole.diameter).sort((a, b) => a - b)
      api.check('孔直径集合 ≈ [' + expectedDiameters.join(', ') + ']（±' + DIAMETER_TOL + ' mm）',
        diameters.length === expectedDiameters.length && diameters.every((diameter, index) => close(diameter, expectedDiameters[index], DIAMETER_TOL)),
        JSON.stringify(diameters))
      for (const truthHole of TRUTH.holes) {
        // 两个 Ø6 孔直径相同，必须按“未被占用的最近圆心”匹配，避免重复命中同一个孔。
        let matched = null
        let matchedIndex = -1
        let matchedDistance = Infinity
        holes.forEach((hole, index) => {
          if (usedHoleIndexes.has(index) || !close(hole.diameter, truthHole.diameter, DIAMETER_TOL)) return
          const center = Array.isArray(hole.center) ? hole.center : []
          const distance = Math.hypot(Number(center[0]) - truthHole.center[0], Number(center[1]) - truthHole.center[1])
          if (Number.isFinite(distance) && distance < matchedDistance) {
            matched = hole
            matchedIndex = index
            matchedDistance = distance
          }
        })
        if (matched) usedHoleIndexes.add(matchedIndex)
        api.check('Ø' + truthHole.diameter + ' 孔存在且圆心 ≈ (' + truthHole.center.join(',') + ') mm',
          Boolean(matched) && matchedDistance <= CENTER_TOL,
          matched ? 'Ø' + fmt(matched.diameter) + ' @(' + matched.center.map((value) => fmt(value)).join(',') + ')，偏差 ' + fmt(matchedDistance) + ' mm' : '未匹配到未被占用的 Ø' + truthHole.diameter + ' 孔')
      }
      api.check('工具输出含圆校验摘要与「校准：是」',
        /圆校验：分析圆 \d+ 个（板内 \d+）→ 保留孔 3 个/.test(String(result.output || '')) && /校准：是/.test(String(result.output || '')),
        tail(result.output, 300))
      // 未校准负例：不允许把像素当毫米静默交付。
      const uncalibratedDir = path.join(topAnalysisDir, 'uncalibrated')
      const uncal = await callTool('image_cad_sketch_features', { analysis: topAnalysisPath, partName: 'image-plate-uncalibrated', outDir: uncalibratedDir })
      api.check('未校准调用返回 ok=true（仅预览）', Boolean(uncal && uncal.ok), (uncal && uncal.error) || '')
      const uncalPath = path.join(uncalibratedDir, 'features.json')
      api.file('未校准 features.json 已写出', uncalPath)
      const uncalDoc = fs.existsSync(uncalPath) ? readJson(uncalPath) : null
      if (uncalDoc) {
        api.check('未校准 calibrated=false', uncalDoc.calibrated === false, 'calibrated=' + uncalDoc.calibrated)
        const warnings = Array.isArray(uncalDoc.warnings) ? uncalDoc.warnings : []
        api.check('未校准警告含「禁止用于制造」', warnings.some((warning) => /禁止用于制造/.test(String(warning))), JSON.stringify(warnings))
        const uncalDimensions = (uncalDoc.part && uncalDoc.part.dimensions) || {}
        api.check('未校准按 1 px = 1 mm 输出（320×200，不得当作毫米交付）',
          close(uncalDimensions.x, TRUTH.contourPx.width, 2) && close(uncalDimensions.y, TRUTH.contourPx.height, 2), JSON.stringify(uncalDimensions))
      }
    })

    await runStep(4, 'image_cad_to_3d：显式 mm/px 校准 → STEP / STL / PNG + bbox / 体积 / 孔数', async (api) => {
      const result = await callTool('image_cad_to_3d', {
        image: MAIN_IMAGE, name: 'drawing-plate-3d', thickness: TRUTH.plateMm.z,
        calibration: { mode: 'explicit', mmPerPixel: TRUTH.mmPerPixel },
      })
      api.check('工具返回 ok=true', Boolean(result && result.ok), (result && result.error) || '')
      if (!result || !result.ok) return
      const reconPath = path.join(WORKSPACE, 'image-cad/drawing-plate-3d', 'recon.json')
      api.file('recon.json 已写出', reconPath)
      const recon = fs.existsSync(reconPath) ? readJson(reconPath) : null
      api.check('recon.json 存在', Boolean(recon))
      if (!recon) return
      api.check('recon.ok=true', recon.ok === true)
      api.check('needsReview=false（显式校准 + 显式板厚，置信度 high）', recon.needsReview === false, 'needsReview=' + recon.needsReview)
      api.check('校准来源 = explicit 且置信度 high',
        (recon.calibration || {}).source === 'explicit' && (recon.calibration || {}).confidence === 'high', JSON.stringify(recon.calibration))
      api.close('校准 mmPerPixel ≈ 0.25', (recon.calibration || {}).mmPerPixel, TRUTH.mmPerPixel, 0.005)
      const geometry = recon.geometry || {}
      const bbox = geometry.bboxMm || []
      api.percent('bbox.x ≈ 80 mm', bbox[0], TRUTH.plateMm.x, BBOX_PERCENT)
      api.percent('bbox.y ≈ 50 mm', bbox[1], TRUTH.plateMm.y, BBOX_PERCENT)
      api.close('bbox.z = 3 mm（板厚）', bbox[2], TRUTH.plateMm.z, 0.01)
      api.check('孔数 = 3', geometry.holeCount === TRUTH.holes.length, '实际 ' + geometry.holeCount)
      api.percent('体积 ≈ 解析值 ' + fmt(TRUTH_VOLUME_MM3, 1) + ' mm³（±2%，孔半径来自描边像素）',
        geometry.volumeMm3, TRUTH_VOLUME_MM3, VOLUME_PERCENT)
      const files = recon.files || {}
      api.file('STEP 产物存在且非空', files.step)
      api.file('STL 产物存在且非空', files.stl)
      api.file('PNG 叠图产物存在且非空', files.png)
      api.file('features.json（to_3d）已写出', files.features)
      if (files.step && fs.existsSync(files.step)) {
        const header = fs.readFileSync(files.step, 'utf8').slice(0, 200)
        api.check('STEP 是 ISO-10303-21 实体文件', /ISO-10303-21/.test(header), header.replace(/\r?\n/g, ' ').slice(0, 100))
      }
      api.image('PNG 叠图尺寸与源图一致（' + TRUTH.canvas.width + '×' + TRUTH.canvas.height + '）',
        files.png, TRUTH.canvas.width, TRUTH.canvas.height)
      const featuresDoc = files.features && fs.existsSync(files.features) ? readJson(files.features) : null
      const holesMm = featuresDoc && Array.isArray(featuresDoc.holesMm) ? featuresDoc.holesMm : []
      api.check('features.json 记录孔 = 3 个', holesMm.length === TRUTH.holes.length, '实际 ' + holesMm.length)
      const radii = holesMm.map((hole) => Number(hole.r)).sort((a, b) => a - b)
      api.check('孔半径集合 ≈ [3, 3, 9] mm（±' + DIAMETER_TOL / 2 + '）',
        radii.length === 3 && close(radii[0], 3, DIAMETER_TOL / 2) && close(radii[1], 3, DIAMETER_TOL / 2) && close(radii[2], 9, DIAMETER_TOL / 2),
        JSON.stringify(radii))
      const centerHole = holesMm.find((hole) => close(hole.r, 9, DIAMETER_TOL / 2))
      api.check('中心 Ø18 圆心 ≈ (40, 25) mm',
        Boolean(centerHole) && close(centerHole.cx, 40, CENTER_TOL) && close(centerHole.cy, 25, CENTER_TOL),
        centerHole ? '(' + fmt(centerHole.cx) + ',' + fmt(centerHole.cy) + ')' : '未找到 r≈9 孔')
      api.check('工具输出含 bbox 与 needsReview：否',
        /bbox：80 × 50 × 3 mm/.test(String(result.output || '')) && /needsReview：否/.test(String(result.output || '')), tail(result.output, 400))
      // 负例：无校准必须被拒绝，不生成毫米几何。
      const noCalibration = await callTool('image_cad_to_3d', { image: MAIN_IMAGE, thickness: TRUTH.plateMm.z, name: 'drawing-plate-no-calibration' })
      api.check('无校准调用被显式拒绝（ok=false 且说明缺校准）',
        Boolean(noCalibration) && noCalibration.ok === false && /校准/.test(String(noCalibration.error || '')), String((noCalibration && noCalibration.error) || '').slice(0, 240))
      api.check('无校准不产出 STEP', !fs.existsSync(path.join(WORKSPACE, 'image-cad/drawing-plate-no-calibration')), '')
    })

    await runStep(5, '多视图厚度：俯视图 + 前视图（80×3 @0.5 mm/px）→ 侧视图推断厚度 ≈ 3 mm', async (api) => {
      const result = await callTool('image_cad_analyze', { images: [MAIN_IMAGE, FRONT_IMAGE], name: 'multiview-plate' })
      api.check('多图 analyze 返回 ok=true', Boolean(result && result.ok), (result && result.error) || '')
      if (!result || !result.ok) return
      const mvAnalysisPath = path.join(WORKSPACE, 'image-cad/multiview-plate/analysis/analysis.json')
      api.file('多视图 analysis.json 已写出', mvAnalysisPath)
      const doc = fs.existsSync(mvAnalysisPath) ? readJson(mvAnalysisPath) : null
      api.check('analysis.json 含 2 个视图', Boolean(doc && Array.isArray(doc.views) && doc.views.length === 2), '实际 ' + (doc && doc.views ? doc.views.length : 0))
      const frontView = doc && Array.isArray(doc.views) ? doc.views[1] : null
      api.check('前视图含闭合轮廓', Boolean(frontView && Array.isArray(frontView.contours) && frontView.contours.length > 0))
      if (!frontView) return
      const frontContours = frontView.contours.slice().sort((a, b) => Number(b.area || 0) - Number(a.area || 0))
      const points = (frontContours[0] || {}).points || []
      if (points.length > 0) {
        const xs = points.map((point) => Number(point[0]))
        const ys = points.map((point) => Number(point[1]))
        api.check('前视图最大轮廓像素包围盒 ≈ ' + TRUTH.front.contourPx.width + '×' + TRUTH.front.contourPx.height + ' px',
          close(Math.max(...xs) - Math.min(...xs), TRUTH.front.contourPx.width, 3) && close(Math.max(...ys) - Math.min(...ys), TRUTH.front.contourPx.height, 2),
          fmt(Math.max(...xs) - Math.min(...xs)) + '×' + fmt(Math.max(...ys) - Math.min(...ys)) + ' px')
      }
      const sketch = await callTool('image_cad_sketch_features', {
        analysis: mvAnalysisPath, partName: 'multiview-plate', widthMm: TRUTH.plateMm.x,
        viewIndex: 0, sideViewIndex: 1, sideKnownWidthMm: TRUTH.front.knownWidthMm,
      })
      api.check('多视图 sketch_features 返回 ok=true', Boolean(sketch && sketch.ok), (sketch && sketch.error) || '')
      if (!sketch || !sketch.ok) return
      const mvFeaturesPath = path.join(path.dirname(mvAnalysisPath), 'features.json')
      api.file('多视图 features.json 已写出', mvFeaturesPath)
      const mvFeatures = fs.existsSync(mvFeaturesPath) ? readJson(mvFeaturesPath) : null
      if (!mvFeatures) return
      const thickness = mvFeatures.thickness || {}
      const sideView = thickness.sideView || {}
      api.check('厚度来源 = side_view（侧视图推断，不是默认值/显式值）', thickness.source === 'side_view', JSON.stringify({ source: thickness.source, value: thickness.value }))
      api.check('侧视图校准依据 = sideKnownWidthMm', sideView.basis === 'sideKnownWidthMm', 'basis=' + sideView.basis)
      api.close('侧视图比例 ≈ 0.5 mm/px（80 mm / 160 px）', sideView.sideMmPerPixel, TRUTH.front.mmPerPixel, 0.02)
      api.close('侧视图轮廓厚度像素 = 6 px', sideView.thicknessPx, TRUTH.front.contourPx.height, 1)
      api.close('推断厚度 ≈ 3 mm（±0.1）', thickness.value, TRUTH.front.truthThicknessMm, 0.1)
      const mvDimensions = (mvFeatures.part && mvFeatures.part.dimensions) || {}
      api.close('多视图 dimensions.z ≈ 3 mm（±0.1）', mvDimensions.z, TRUTH.front.truthThicknessMm, 0.1)
      api.percent('多视图 dimensions.x ≈ 80 mm（俯视图）', mvDimensions.x, TRUTH.plateMm.x, BBOX_PERCENT)
      api.percent('多视图 dimensions.y ≈ 50 mm（俯视图）', mvDimensions.y, TRUTH.plateMm.y, BBOX_PERCENT)
      const mvFeaturesList = (mvFeatures.part && Array.isArray(mvFeatures.part.features)) ? mvFeatures.part.features : []
      api.check('多视图孔数 = 3（圆校验未退化）', mvFeaturesList.filter((feature) => feature && feature.op === 'hole').length === TRUTH.holes.length)
      api.check('工具输出含「厚度：3 mm（来源：侧视图推断）」', /厚度：[\d.]+ mm（来源：侧视图推断）/.test(String(sketch.output || '')), tail(sketch.output, 300))
      // image_cad_to_3d 的多视图厚度路径：无显式 thickness 时用 sideImage + sideMmPerPixel 推断。
      const sideResult = await callTool('image_cad_to_3d', {
        image: MAIN_IMAGE, name: 'drawing-plate-3d-multiview',
        calibration: { mode: 'explicit', mmPerPixel: TRUTH.mmPerPixel },
        sideImage: FRONT_IMAGE, sideMmPerPixel: TRUTH.front.mmPerPixel,
      })
      api.check('to_3d 侧视图厚度链路返回 ok=true', Boolean(sideResult && sideResult.ok), (sideResult && sideResult.error) || '')
      if (!sideResult || !sideResult.ok) return
      const sideReconPath = path.join(WORKSPACE, 'image-cad/drawing-plate-3d-multiview/recon.json')
      api.file('多视图 recon.json 已写出', sideReconPath)
      const sideRecon = fs.existsSync(sideReconPath) ? readJson(sideReconPath) : null
      if (!sideRecon) return
      const sideBbox = (sideRecon.geometry || {}).bboxMm || []
      api.percent('多视图 bbox.x ≈ 80 mm', sideBbox[0], TRUTH.plateMm.x, BBOX_PERCENT)
      api.percent('多视图 bbox.y ≈ 50 mm', sideBbox[1], TRUTH.plateMm.y, BBOX_PERCENT)
      api.close('多视图 bbox.z ≈ 3 mm（侧视图推断厚度）', sideBbox[2], TRUTH.front.truthThicknessMm, 0.1)
      const thicknessLine = String(sideResult.output || '').match(/板厚：([\d.]+) mm（来源 ([\w-]+)）/)
      api.check('to_3d 板厚来源 = side-view 且数值 ≈ 3 mm',
        Boolean(thicknessLine) && thicknessLine[2] === 'side-view' && close(Number(thicknessLine[1]), 3, 0.1),
        thicknessLine ? thicknessLine[1] + ' mm（' + thicknessLine[2] + '）' : tail(sideResult.output, 300))
      api.check('侧视图厚度置信度 medium → needsReview=true（保守标注，需人工确认）',
        sideRecon.needsReview === true && /置信度/.test(JSON.stringify(sideRecon.reviewReasons || [])),
        'needsReview=' + sideRecon.needsReview + ' reasons=' + JSON.stringify(sideRecon.reviewReasons || []))
    })
  } finally {
    try { dispose() } catch { /* 释放失败不影响验收结论 */ }
  }

  const elapsed = ((Date.now() - startedAt) / 1000).toFixed(1)
  const passedSteps = results.filter((item) => item.pass).length
  const failedSteps = results.length - passedSteps
  const allChecks = results.flatMap((item) => item.checks)
  const failedChecks = allChecks.filter((item) => !item.ok)
  console.log('')
  console.log('============================================================')
  console.log('汇总：步骤 ' + passedSteps + '/' + results.length + ' PASS；检查 ' +
    (allChecks.length - failedChecks.length) + '/' + allChecks.length + ' PASS；耗时 ' + elapsed + ' s')
  console.log('产物：' + rel(BUILD_DIR) + '（fixture / analysis.json / features.json / STEP / STL / PNG / recon.json）')
  if (failedSteps > 0) {
    console.log('失败项：')
    for (const item of results.filter((entry) => !entry.pass)) {
      console.log('  · ' + item.id + ') ' + item.title)
      for (const check of item.checks.filter((entry) => !entry.ok)) console.log('      ✗ ' + check.label + (check.detail ? '  —  ' + check.detail : ''))
    }
    if (logs.some((entry) => entry.level === 'error')) {
      console.log('插件日志（error）：' + JSON.stringify(logs.filter((entry) => entry.level === 'error').slice(-3)))
    }
    console.log('结论：图片 → CAD 回归未通过（退出码 ' + EXIT_FAIL + '）。')
    return EXIT_FAIL
  }
  console.log('结论：图片 → CAD 回归全部通过（真实 image 插件工具链：analyze → sketch_features → to_3d；' +
    '毫米校准、孔数/直径、STEP/STL/PNG、bbox 均符合真值）。')
  return EXIT_PASS
}

const exitCode = await main().catch((error) => {
  console.error('验收脚本异常：' + String((error && error.stack) || error))
  return EXIT_FAIL
})
process.exitCode = exitCode
