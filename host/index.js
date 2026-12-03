/**
 * Fabbox CADQuery 插件 —— 宿主半部。
 *
 * 自然语言 CAD：Agent 依据用户描述编写 CADQuery（OCCT/OpenCascade）Python，
 * 插件在会话工作区内执行，返回 STEP / STL / DXF / SVG 文件以及渲染好的 PNG 预览。
 *
 * 信任边界：插件宿主半部属于可信代码（见 docs/插件开发/兼容层.md）。生成的 Python
 * 在最小环境的子进程里执行（不传 API Key 与代理凭据）；但它仍能以用户身份写文件，
 * 因此只运行你确认要跑的模型。
 */
import { spawn, spawnSync } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import fsp from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { buildLocalScript } from './cadquery/local_templates.js'
import { expectedMass, numberParam, partTemplateScript } from './cadquery/templates.js'
import { CADQUERY_TOOL_DEFINITIONS } from './cadquery/tools.js'
import { DRAWING_TOOL_DEFINITIONS } from './drawing/tools.js'
import { STEP_TOOL_DEFINITIONS } from './step/tools.js'
import { TOOL_GENERATE, TOOL_REFERENCE, TOOL_LOCAL, TOOL_DRAWING_SET, TOOL_DRAWING_VIEWS, TOOL_PART_BUILD, TOOL_ASSEMBLY_BUILD, TOOL_DRAWING_COMPARE, TOOL_PART_PLAN, TOOL_DXF_EXTRACT, TOOL_DXF_AUDIT, TOOL_DRAWING_RECONST, TOOL_STEP_INSPECT, TOOL_STEP_HEAL, TOOL_DXF_CLEAN, TOOL_DELIVER, TOOL_PROFILE_EXTRACT, TOOL_SHEET_CENSUS } from './tool-names.js'

// STEP 识别结果的粗类中文名（与 step_inspect.py 的 CONFIDENCE 键一致）。
const STEP_FEATURE_LABELS = {
  hole: '孔', pocket: '口袋/槽', step: '台阶', passage: '通道', chamfer: '倒角', fillet: '圆角',
}
const ALLOWED_FORMATS = new Set(['step', 'stl', 'dxf', 'svg'])
const DEFAULT_FORMATS = ['step', 'stl', 'dxf', 'svg']
const MAX_SCRIPT_CHARS = 200000
const MAX_OUTPUT_FILE_BYTES = 120 * 1024 * 1024
const STANDARD_TIMEOUT_SECONDS = 180

const PYTHON_CANDIDATES = [
  process.env.FABBOX_CADQUERY_PYTHON,
  'python', 'python3', 'py',
  '/opt/anaconda3/bin/python3',
  '/opt/homebrew/bin/python3',
  '/usr/local/bin/python3',
  '/usr/bin/python3',
].filter((candidate) => typeof candidate === 'string' && candidate.trim() !== '')

const MPL_DIR = path.join(os.tmpdir(), 'fabbox-cadquery-mpl')

let detectedPython = null
let detectedAuditPython = null
let detectedDxfPython = null
let detectedReconPython = null

function pluginLogger(ctx) {
  return ctx && ctx.logger ? ctx.logger : { info: console.info, warn: console.warn, error: console.error }
}

function childEnv() {
  const env = {
    PATH: process.env.PATH || '/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin',
    HOME: process.env.HOME || os.homedir(),
    LANG: process.env.LANG || 'en_US.UTF-8',
    PYTHONIOENCODING: 'utf-8',
    MPLCONFIGDIR: MPL_DIR,
  }
  if (process.platform === 'win32') {
    env.USERPROFILE = process.env.USERPROFILE || env.HOME
    env.TEMP = process.env.TEMP || os.tmpdir()
    env.TMP = process.env.TMP || os.tmpdir()
  }
  return env
}

function probePython(command) {
  try {
    const probe = spawnSync(command, ['-c', 'import importlib.util as u, sys; mods=["cadquery","OCP"]; sys.exit(0 if all(u.find_spec(m) for m in mods) else 1)'], {
      timeout: 30000,
      env: childEnv(),
      encoding: 'utf8',
      windowsHide: true,
    })
    return probe.status === 0
  } catch {
    return false
  }
}

function probeAuditPython(command) {
  try {
    const probe = spawnSync(command, ['-c', 'import importlib.util as u, sys; mods=["fitz","pdfplumber"]; sys.exit(0 if all(u.find_spec(m) for m in mods) else 1)'], {
      timeout: 30000,
      env: childEnv(),
      encoding: 'utf8',
      windowsHide: true,
    })
    return probe.status === 0
  } catch {
    return false
  }
}

function probeDxfPython(command) {
  try {
    const probe = spawnSync(command, ['-c', 'import importlib.util as u, sys; sys.exit(0 if u.find_spec("ezdxf") else 1)'], {
      timeout: 30000,
      env: childEnv(),
      encoding: 'utf8',
      windowsHide: true,
    })
    return probe.status === 0
  } catch {
    return false
  }
}

/** 找到能导入 ezdxf 的 Python，用于 DWG/DXF 分析；结果按进程缓存。 */
function resolveDxfPython(config, logger) {
  if (detectedDxfPython !== null) return detectedDxfPython
  const configured = config && typeof config.pythonPath === 'string' ? config.pythonPath.trim() : ''
  const candidates = configured !== ''
    ? [configured, ...PYTHON_CANDIDATES.filter((candidate) => candidate !== configured)]
    : PYTHON_CANDIDATES
  for (const candidate of candidates) {
    if (probeDxfPython(candidate)) {
      detectedDxfPython = candidate
      logger.info('DWG/DXF Python 解释器已就绪', { python: candidate })
      return candidate
    }
  }
  const auditPython = resolveAuditPython(config, logger)
  if (auditPython !== null && probeDxfPython(auditPython)) {
    detectedDxfPython = auditPython
    return auditPython
  }
  return null
}

/** 找到带 PyMuPDF + pdfplumber 的 Python，用于图纸集分析；结果按进程缓存。 */
function resolveAuditPython(config, logger) {
  if (detectedAuditPython !== null) return detectedAuditPython
  const configured = config && typeof config.pythonPath === 'string' ? config.pythonPath.trim() : ''
  const candidates = configured !== ''
    ? [configured, ...PYTHON_CANDIDATES.filter((candidate) => candidate !== configured)]
    : PYTHON_CANDIDATES
  for (const candidate of candidates) {
    if (probeAuditPython(candidate)) {
      detectedAuditPython = candidate
      logger.info('图纸集审计 Python 解释器已就绪', { python: candidate })
      return candidate
    }
  }
  const cadPython = resolvePython(config, logger)
  if (cadPython !== null && probeAuditPython(cadPython)) {
    detectedAuditPython = cadPython
    return cadPython
  }
  logger.warn('未找到含 PyMuPDF + pdfplumber 的 Python', { tried: candidates })
  return null
}

/** 重建设链路需要 cadquery/OCP（导出+HLR）+ ezdxf（DWG/DXF）+ numpy/Pillow（重投影）；PDF 另需 PyMuPDF。 */
function probeReconPython(command) {
  try {
    const probe = spawnSync(command, ['-c', 'import importlib.util as u, sys; mods=["cadquery","OCP","ezdxf","numpy","PIL"]; sys.exit(0 if all(u.find_spec(m) for m in mods) else 1)'], {
      timeout: 30000,
      env: childEnv(),
      encoding: 'utf8',
      windowsHide: true,
    })
    return probe.status === 0
  } catch {
    return false
  }
}

function resolveReconPython(config, logger) {
  if (detectedReconPython !== null) return detectedReconPython
  const configured = config && typeof config.pythonPath === 'string' ? config.pythonPath.trim() : ''
  const candidates = configured !== ''
    ? [configured, ...PYTHON_CANDIDATES.filter((candidate) => candidate !== configured)]
    : PYTHON_CANDIDATES
  for (const candidate of candidates) {
    if (probeReconPython(candidate)) {
      detectedReconPython = candidate
      logger.info('图纸重建 Python 解释器已就绪', { python: candidate })
      return candidate
    }
  }
  logger.warn('未找到可导入 cadquery/OCP/ezdxf/numpy/Pillow 的 Python', { tried: candidates })
  return null
}

/** 找到第一个能导入 cadquery + OCP 的 Python；结果按进程缓存。 */
function resolvePython(config, logger) {
  if (detectedPython !== null) return detectedPython
  const configured = config && typeof config.pythonPath === 'string' ? config.pythonPath.trim() : ''
  const candidates = configured !== ''
    ? [configured, ...PYTHON_CANDIDATES.filter((candidate) => candidate !== configured)]
    : PYTHON_CANDIDATES
  for (const candidate of candidates) {
    if (probePython(candidate)) {
      detectedPython = candidate
      logger.info('CADQuery Python 解释器已就绪', { python: candidate })
      return candidate
    }
  }
  logger.warn('未找到可导入 cadquery 的 Python', { tried: candidates })
  return null
}

function clampTimeout(config, args) {
  const raw = typeof args.timeoutSeconds === 'number' && Number.isFinite(args.timeoutSeconds)
    ? args.timeoutSeconds
    : Number(config && config.timeoutSeconds)
  if (!Number.isFinite(raw)) return STANDARD_TIMEOUT_SECONDS
  return Math.min(600, Math.max(10, Math.round(raw)))
}

function safeName(input) {
  const base = typeof input === 'string' && input.trim() !== '' ? input.trim() : 'model'
  const cleaned = base.replace(/[^\w\u4e00-\u9fa5.-]+/g, '_').replace(/^[._]+/, '').slice(0, 64)
  return cleaned === '' ? 'model' : cleaned
}

function safeSubdir(input) {
  const raw = typeof input === 'string' && input.trim() !== '' ? input.trim() : 'cad'
  const normalized = raw.replace(/\\/g, '/').replace(/^\/+/, '').split('/').filter((part) => part !== '' && part !== '.').join('/')
  if (normalized === '' || normalized.split('/').some((part) => part === '..')) return 'cad'
  return normalized
}

function isInside(root, target) {
  const relative = path.relative(root, target)
  return relative === '' || (!relative.startsWith('..' + path.sep) && relative !== '..' && !path.isAbsolute(relative))
}

function normalizeFormats(input) {
  const requested = Array.isArray(input) ? input : typeof input === 'string' ? input.split(',') : []
  const formats = requested.map((value) => String(value).trim().toLowerCase().replace(/^\./, '')).filter((value) => ALLOWED_FORMATS.has(value))
  const unique = Array.from(new Set(formats))
  const base = unique.length > 0 ? unique : [...DEFAULT_FORMATS]
  // 3D 输出始终附一张 PNG 预览，Fabbox 的图片查看器才能直接显示。
  if ((base.includes('step') || base.includes('stl')) && !base.includes('png')) base.push('png')
  return base
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB']
  let value = bytes
  let index = 0
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1 }
  return (index === 0 ? String(Math.round(value)) : value.toFixed(1)) + ' ' + units[index]
}

function readResultLine(stdout) {
  const lines = String(stdout || '').split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index]
    if (!line.startsWith('FABBOX_CADQUERY_RESULT ')) continue
    try {
      return JSON.parse(line.slice('FABBOX_CADQUERY_RESULT '.length))
    } catch {
      return null
    }
  }
  return null
}

/**
 * 脚本自己的 stdout（去掉 runner 的结果行），用于把自检结果回传给模型。
 * 成功时也要返回：否则 print 出来的检查项只能靠模型再写文件读回来。
 */
export function scriptOutputText(stdout) {
  return String(stdout || '')
    .split(/\r?\n/)
    .filter((line) => !line.trimStart().startsWith('FABBOX_CADQUERY_RESULT '))
    .join('\n')
    .trim()
}

function tail(text, max) {
  const value = typeof text === 'string' ? text : ''
  const limit = typeof max === 'number' ? max : 4000
  return value.length > limit ? '…' + value.slice(-limit) : value
}

async function runProcess(command, args, options) {
  return await new Promise((resolve) => {
    let stdout = ''
    let stderr = ''
    let timedOut = false
    let settled = false
    const child = spawn(command, args, {
      cwd: options.cwd,
      env: options.env,
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const cap = (chunk, current) => (current.length > 2500000 ? current : current + chunk.toString('utf8'))
    if (child.stdout) child.stdout.on('data', (chunk) => { stdout = cap(chunk, stdout) })
    if (child.stderr) child.stderr.on('data', (chunk) => { stderr = cap(chunk, stderr) })
    const timer = setTimeout(() => {
      timedOut = true
      try { child.kill('SIGKILL') } catch {}
    }, options.timeoutMs)
    const onAbort = () => { try { child.kill('SIGKILL') } catch {} }
    if (options.signal) options.signal.addEventListener('abort', onAbort, { once: true })
    const finish = (code, signal) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (options.signal) options.signal.removeEventListener('abort', onAbort)
      resolve({ code, signal, stdout, stderr, timedOut })
    }
    child.on('error', (error) => { stderr += '\n' + String(error && error.message ? error.message : error); finish(null, null) })
    child.on('close', (code, signal) => finish(code, signal))
  })
}

async function generate(args, ctx, config, runnerPath) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区，无法写入 CAD 文件', durationMs: Date.now() - startedAt }
  }
  if (ctx.permission === 'readonly') {
    return { ok: false, output: '', error: '当前权限模式为只读，无法写入 CAD 文件；请切换到工作区写入模式', durationMs: Date.now() - startedAt }
  }
  const script = typeof args.script === 'string' ? args.script : ''
  if (script.trim() === '') {
    return { ok: false, output: '', error: '缺少参数：script（CADQuery Python 代码）', durationMs: Date.now() - startedAt }
  }
  if (script.length > MAX_SCRIPT_CHARS) {
    return { ok: false, output: '', error: 'CADQuery 脚本过长（上限 ' + MAX_SCRIPT_CHARS + ' 字符）', durationMs: Date.now() - startedAt }
  }
  if (!fs.existsSync(runnerPath)) {
    return { ok: false, output: '', error: '插件缺少 runner.py，无法执行 CADQuery', durationMs: Date.now() - startedAt }
  }
  const python = resolvePython(config, logger)
  if (python === null) {
    return {
      ok: false,
      output: '',
      error: '未找到可用的 CADQuery 环境。请安装：python3 -m pip install cadquery，或在插件设置里填写 Python 解释器路径；也可设置环境变量 FABBOX_CADQUERY_PYTHON。',
      durationMs: Date.now() - startedAt,
    }
  }
  const subdir = safeSubdir(config && config.outputSubdir)
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录不在会话工作区内，已拒绝写入', durationMs: Date.now() - startedAt }
  }
  const name = safeName(args.name)
  const formats = normalizeFormats(args.formats)
  const timeoutMs = clampTimeout(config, args) * 1000
  const tempDir = await fsp.mkdtemp(path.join(os.tmpdir(), 'fabbox-cadquery-'))
  try {
    await fsp.mkdir(outDir, { recursive: true })
    await fsp.mkdir(MPL_DIR, { recursive: true })
    const requestPath = path.join(tempDir, 'request.json')
    await fsp.writeFile(requestPath, JSON.stringify({ script, name, outDir, formats }), 'utf8')
    const result = await runProcess(python, [runnerPath, requestPath], {
      cwd: workspacePath,
      env: childEnv(),
      timeoutMs,
      signal: ctx.signal,
    })
    if (result.timedOut) {
      return { ok: false, output: '', error: 'CADQuery 生成超过 ' + Math.round(timeoutMs / 1000) + ' 秒，已终止', durationMs: Date.now() - startedAt }
    }
    const payload = readResultLine(result.stdout)
    if (payload === null) {
      return {
        ok: false,
        output: tail(result.stdout, 1500),
        error: 'CADQuery runner 没有返回结果。\nSTDERR:\n' + tail(result.stderr, 3000),
        durationMs: Date.now() - startedAt,
      }
    }
    if (payload.ok !== true) {
      return { ok: false, output: tail(result.stdout, 1200), error: String(payload.error || 'CADQuery 生成失败'), durationMs: Date.now() - startedAt }
    }
    const files = Array.isArray(payload.files) ? payload.files.filter((file) => file && typeof file.path === 'string') : []
    const insideFiles = []
    for (const file of files) {
      try {
        const stat = fs.statSync(file.path)
        if (!isInside(workspacePath, file.path) || !stat.isFile() || stat.size > MAX_OUTPUT_FILE_BYTES) continue
        insideFiles.push({ format: String(file.format || ''), path: file.path, bytes: stat.size })
      } catch {}
    }
    if (insideFiles.length === 0) {
      const formatErrors = Array.isArray(payload.errors) ? payload.errors.join('\n') : ''
      return {
        ok: false,
        output: '',
        error: 'CADQuery 没有生成可用的文件。' + (formatErrors !== '' ? '\n' + formatErrors : ''),
        durationMs: Date.now() - startedAt,
      }
    }
    const relative = (file) => path.relative(workspacePath, file.path).split(path.sep).join('/')
    const lines = insideFiles.map((file) => '· ' + relative(file) + ' (' + file.format.toUpperCase() + ', ' + formatBytes(file.bytes) + ')')
    const meta = payload.meta && typeof payload.meta === 'object' ? payload.meta : {}
    const metaLines = []
    if (typeof meta.volume === 'number') metaLines.push('体积：' + meta.volume + ' mm³')
    if (meta.bbox && typeof meta.bbox === 'object') {
      metaLines.push('包围盒：' + [meta.bbox.x, meta.bbox.y, meta.bbox.z].map((value) => Math.round(Number(value) * 100) / 100).join(' × ') + ' mm')
    }
    const errors = Array.isArray(payload.errors) ? payload.errors.filter((item) => typeof item === 'string' && item !== '') : []
    const summary = typeof args.summary === 'string' && args.summary.trim() !== '' ? args.summary.trim() : name + '（CADQuery 生成）'
    const primary = pickDeliverableFile(insideFiles)
    const kindMap = { png: 'image', svg: 'image', jpg: 'image', jpeg: 'image', dxf: 'drawing', step: 'drawing', stp: 'drawing', stl: 'other' }
    const deliverable = {
      id: 'cad-' + crypto.createHash('sha1').update(relative(primary) + ':' + primary.bytes).digest('hex').slice(0, 12),
      name: path.basename(primary.path),
      path: primary.path,
      kind: kindMap[primary.format] || 'other',
      size: primary.bytes,
      createdAt: Date.now(),
      description: summary,
    }
    const is2dResult = insideFiles.every((file) => file.format === 'dxf' || file.format === 'svg')
    // 脚本里的 print（自检、干涉检查、逐件体积）原先只在失败时回传，成功时会丢，
    // 模型只能再写文件读回来。这里去掉结果行后一并返回，保留末尾 4000 字符。
    const scriptStdout = scriptOutputText(result.stdout)
    const output = [
      'CADQuery 已生成「' + name + '」（' + (is2dResult || payload.kind === '2d' ? '2D 图纸' : '3D 实体') + '）',
      ...lines,
      ...(metaLines.length > 0 ? ['', ...metaLines] : []),
      ...(scriptStdout !== '' ? ['', '脚本输出：', tail(scriptStdout, 4000)] : []),
      ...(errors.length > 0 ? ['', '部分格式未导出：', ...errors.map((item) => '· ' + item)] : []),
      '',
      '文件已写入当前工作区，可在右侧预览用「工作区文件」或交付物卡片打开。',
    ].join('\n')
    logger.info('CADQuery 生成完成', { name, kind: payload.kind, formats: insideFiles.map((file) => file.format), workspace: workspacePath })
    return { ok: true, output, durationMs: Date.now() - startedAt, deliverable }
  } catch (error) {
    return { ok: false, output: '', error: 'CADQuery 执行失败：' + (error instanceof Error ? error.message : String(error)), durationMs: Date.now() - startedAt }
  } finally {
    await fsp.rm(tempDir, { recursive: true, force: true }).catch(() => undefined)
  }
}

function pickDeliverableFile(files) {
  const priority = ['png', 'svg', 'dxf', 'step', 'stl']
  for (const format of priority) {
    const found = files.find((file) => file.format === format)
    if (found !== undefined) return found
  }
  return files[0]
}


function nativeDeliverable(workspacePath, filePath, description) {
  let stat
  try {
    stat = fs.statSync(filePath)
  } catch {
    return null
  }
  if (!stat.isFile()) return null
  const relativePath = path.relative(workspacePath, filePath).split(path.sep).join('/')
  const format = path.extname(filePath).slice(1).toLowerCase()
  const kind = ['png', 'svg', 'jpg', 'jpeg', 'webp'].includes(format)
    ? 'image'
    : ['step', 'stp', 'iges', 'igs', 'dxf', 'dwg', 'pdf'].includes(format)
      ? 'drawing'
      : format === 'stl' ? 'other' : 'other'
  return {
    id: 'sc-' + crypto.createHash('sha1').update(relativePath + ':' + stat.size).digest('hex').slice(0, 12),
    name: path.basename(filePath),
    path: path.resolve(filePath),
    kind,
    size: stat.size,
    createdAt: Date.now(),
    description,
  }
}



function fmtNumber(value, digits = 2) {
  const n = Number(value)
  return Number.isFinite(n) ? String(Math.round(n * Math.pow(10, digits)) / Math.pow(10, digits)) : '-'
}


























/** 尺寸先验 -> 一行可读文本（只列有中位数的项）。 */




const REFERENCE = [
  'CADQuery（OCCT）速查：在 script 中把最终对象赋给 result，插件负责导出。',
  '',
  '预置命名空间：cq = cadquery，exporters = cadquery.exporters。',
  '',
  '1) 3D 实体（STEP/STL + PNG 预览）',
  'result = (',
  '    cq.Workplane("XY")',
  '    .box(120, 80, 12)',
  '    .faces(">Z").workplane()',
  '    .rect(100, 60, forConstruction=True).vertices().hole(6)',
  '    .edges("|Z").fillet(3)',
  ')',
  '',
  '2) 带拉伸/切除的支架',
  'base = cq.Workplane("XY").rect(90, 40).extrude(6)',
  'boss = cq.Workplane("XY").workplane(offset=6).circle(14).extrude(18)',
  'hole = cq.Workplane("XY").center(0, 0).circle(6).extrude(40)',
  'result = base.union(boss).cut(hole)',
  '',
  '3) 2D 图纸（DXF/SVG）：使用 section() 或 2D Workplane',
  'result = cq.Workplane("XY").box(120, 80, 12).section()',
  '',
  '4) 装配体',
  'assembly = cq.Assembly()',
  'assembly.add(cq.Workplane("XY").box(40, 20, 5), name="plate", color=cq.Color("#4f83f1"))',
  'assembly.add(cq.Workplane("XY").workplane(offset=5).circle(6).extrude(12), name="boss")',
  'result = assembly',
  '',
  '注意：',
  '- 编程式建模优先使用显式尺寸；未知尺寸先假设并写注释。',
  '- 导出 2D 时 script 用 section()/2D 轮廓；导出 3D 时 result 为实体，dxf/svg 可能失败，可只请求 step/stl。',
  '- MM 为默认单位。不要手动调用 exporters.export 写任意路径，插件会统一导出到工作区 cad/。',
].join('\n')


/** 从 Phase-B 视图 PNG 里提取通用的 2D 轮廓（供拉伸/旋转使用）。 */
async function extractDrawingProfile(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const viewsJson = typeof args.viewsJson === 'string' ? args.viewsJson.trim() : ''
  if (viewsJson === '') {
    return { ok: false, output: '', error: '缺少参数：viewsJson（阶段 B 视图 JSON）', durationMs: 0 }
  }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区', durationMs: Date.now() - startedAt }
  }
  const resolvedJson = path.isAbsolute(viewsJson) ? viewsJson : path.resolve(workspacePath, viewsJson)
  if (!fs.existsSync(resolvedJson)) {
    return { ok: false, output: '', error: '视图 JSON 不存在：' + resolvedJson, durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_profile.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 drawing_profile.py', durationMs: Date.now() - startedAt }
  }
  const python = resolveAuditPython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到可导入 OpenCV 的 Python', durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/profiles')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({
    viewsJson: resolvedJson,
    viewIndex: Number(args.viewIndex) || 1,
    png: typeof args.png === 'string' && args.png.trim() !== '' ? args.png.trim() : undefined,
    outputDir: outDir,
    ...(typeof args.hatchMode === 'string' && args.hatchMode.trim() !== '' ? { hatchMode: args.hatchMode.trim() } : {}),
  })], { timeoutMs: 180000, maxBuffer: 16 * 1024 * 1024, env: childEnv(), encoding: 'utf8', windowsHide: true })
  const stdout = String(running.stdout || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_PROFILE_RESULT '))
  if (!line) {
    return { ok: false, output: tailText(stdout, 800), error: '轮廓提取没有返回结果' + (running.stderr ? '：' + tailText(running.stderr, 600) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_PROFILE_RESULT '.length)) } catch (error) {
    return { ok: false, output: '', error: '轮廓结果解析失败：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: '轮廓提取失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const output = [
    '轮廓提取完成：' + payload.viewIndex + ' 号视图；点数 ' + payload.points,
    '· 面积：' + payload.areaMm2 + ' mm²；外包尺寸：' + payload.bboxMm[0] + ' × ' + payload.bboxMm[1] + ' mm',
    '· 输出：' + path.relative(workspacePath, payload.output),
    '· 注意：只取最大外轮廓，内孔/槽需单独作为孔特征添加。',
    ...(payload.warnings || []).map((item) => '· ' + item),
  ].join('\n')
  logger.info('轮廓提取完成', { viewsJson: resolvedJson, viewIndex: payload.viewIndex })
  return { ok: true, output, durationMs: Date.now() - startedAt }
}

/** 通用的 DWG/DXF 目录审计：标题、BOM、覆盖率与冲突。 */
async function auditDxfDrawings(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const folder = typeof args.path === 'string' ? args.path.trim() : ''
  if (folder === '' || !fs.existsSync(folder) || !fs.statSync(folder).isDirectory()) {
    return { ok: false, output: '', error: '需要存在的 DWG/DXF 目录：' + folder, durationMs: Date.now() - startedAt }
  }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区', durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_dxf_audit.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 drawing_dxf_audit.py', durationMs: Date.now() - startedAt }
  }
  const python = resolveDxfPython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到可导入 ezdxf 的 Python（DWG 还需 dwg2dxf）', durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/vector-audit')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({ path: folder, outputDir: outDir })], {
    timeoutMs: 600000,
    maxBuffer: 64 * 1024 * 1024,
    env: childEnv(),
    encoding: 'utf8',
    windowsHide: true,
  })
  const stdout = String(running.stdout || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DXF_AUDIT_RESULT '))
  if (!line) {
    return { ok: false, output: tailText(stdout, 1200), error: 'DWG/DXF 审计没有返回结果' + (running.stderr ? '：' + tailText(running.stderr, 800) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_DXF_AUDIT_RESULT '.length)) } catch (error) {
    return { ok: false, output: '', error: '审计结果解析失败：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: 'DWG/DXF 审计失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const summary = payload.summary || {}
  const output = [
    'DWG/DXF 图纸集审计完成：' + summary.files + ' 个文件，解析成功 ' + summary.parsed + '，失败 ' + summary.failed,
    '· 机械件 ' + summary.mechanicalItems + '；有图 ' + summary.withDrawings + '；缺图 ' + summary.missing + '；冲突 ' + summary.conflicts,
    '· 无 BOM ' + summary.noBom + '；无图号 ' + summary.noTitle + '；BOM 来源：' + (summary.bomSource || '未识别'),
    '· 输出：' + path.join(subdir, 'dxf-audit.md') + '、dxf-audit.json、dxf-bom.json',
    '注意：DWG/DXF 标题栏/BOM 依赖文字实体；minimal DXF 会丢失块属性和部分文字。',
  ].join('\n')
  logger.info('DWG/DXF 审计完成', { folder, summary })
  return { ok: true, output, durationMs: Date.now() - startedAt }
}

/**
 * 把工作区里的 CAD 产物与报告打包到面向用户的交付目录。
 *
 * 交付约束：绝不写进会话工作区（不要项目内的 deliverables/）。默认目标是
 * ~/Downloads/Fabbox/<name>/；调用方可以传绝对 `outDir` 指定工作区外的其他目录。
 */
function deliverDrawingOutput(args, ctx) {
  const startedAt = Date.now()
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') return { ok: false, output: '', error: '缺少会话工作区', durationMs: 0 }
  const name = safeName(args && args.name ? args.name : 'drawing-3d-delivery')
  const defaultRoot = path.join(os.homedir(), 'Downloads', 'Fabbox', name)
  const requested = args && typeof args.outDir === 'string' ? args.outDir.trim() : ''
  if (requested !== '' && !path.isAbsolute(requested)) {
    return { ok: false, output: '', error: 'outDir 必须是绝对路径：' + requested, durationMs: Date.now() - startedAt }
  }
  const root = requested !== '' ? path.resolve(requested) : defaultRoot
  if (root === path.parse(root).root || root === os.homedir()) {
    return { ok: false, output: '', error: '交付目录不合法（不能是文件系统根目录或用户主目录）：' + root, durationMs: Date.now() - startedAt }
  }
  if (isInside(workspacePath, root)) {
    return {
      ok: false,
      output: '',
      error: '禁止在项目/会话工作区内创建交付物目录：' + root + '。请传入工作区之外的 outDir（绝对路径），或省略 outDir 使用默认下载目录 ' + defaultRoot,
      durationMs: Date.now() - startedAt,
    }
  }
  if (fs.existsSync(root)) fs.rmSync(root, { recursive: true, force: true })
  fs.mkdirSync(root, { recursive: true })
  const includeDirs = ['drawing-set', 'cad']
  const copied = []
  const files = []
  for (const dir of includeDirs) {
    const source = path.join(workspacePath, dir)
    if (!fs.existsSync(source)) continue
    const target = path.join(root, dir)
    try {
      fs.cpSync(source, target, { recursive: true })
      const walk = (folder) => {
        for (const entry of fs.readdirSync(folder, { withFileTypes: true })) {
          const full = path.join(folder, entry.name)
          if (entry.isDirectory()) walk(full)
          else if (entry.isFile()) files.push(full)
        }
      }
      walk(target)
      copied.push(dir)
    } catch (error) {
      return { ok: false, output: '', error: '复制失败：' + String(error), durationMs: Date.now() - startedAt }
    }
  }
  const report = [
    '# 图纸集 → 3D 交付包',
    '',
    '- 名称：' + name,
    '- 生成时间：' + new Date().toISOString(),
    '- 来源工作区：' + workspacePath,
    '',
    '## 内容',
    '',
    ...copied.map((dir) => '- `' + dir + '/`'),
    '',
    '## 文件清单',
    '',
    ...files.map((file) => '- `' + path.relative(root, file) + '`（' + Math.round(fs.statSync(file).size / 1024) + ' KB）'),
    '',
    '## 说明',
    '',
    '- 本包由 Fabbox 图纸集流水线自动收集；复杂零件的近似/假设请以 reports 与对比 overlay 为准。',
  ].join('\n')
  fs.writeFileSync(path.join(root, 'DELIVERY.md'), report, 'utf8')
  let zipPath = null
  try {
    if (files.length > 0) {
      const zipCandidate = path.join(path.dirname(root), path.basename(root) + '.zip')
      const zipped = spawnSync('zip', ['-qr', zipCandidate, path.basename(root)], { cwd: path.dirname(root), encoding: 'utf8' })
      zipPath = zipped.status === 0 ? zipCandidate : null
    }
  } catch (error) {
    zipPath = null
  }
  const output = [
    '交付包已生成：' + root + '/',
    '· 收集目录：' + (copied.join('、') || '无'),
    '· 文件数：' + files.length,
    '· 说明：' + path.join(root, 'DELIVERY.md'),
    ...(zipPath ? ['· ZIP：' + zipPath] : []),
  ].join('\n')
  return { ok: true, output, durationMs: Date.now() - startedAt }
}

/** STEP 特征识别：导入已有 STEP，按几何规则给出加工特征与尺寸。只读。 */
async function inspectStepPart(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const target = typeof args.path === 'string' ? args.path.trim() : ''
  if (target === '') return { ok: false, output: '', error: '缺少参数：path（STEP 文件）', durationMs: 0 }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  const filePath = path.isAbsolute(target) ? target : path.resolve(workspacePath || process.cwd(), target)
  if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
    return { ok: false, output: '', error: 'STEP 文件不存在：' + filePath, durationMs: Date.now() - startedAt }
  }
  if (!/\.(step|stp)$/i.test(filePath)) {
    return { ok: false, output: '', error: '只支持 .step/.stp：' + path.basename(filePath), durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'step', 'step_inspect.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 step_inspect.py', durationMs: Date.now() - startedAt }
  }
  const python = resolvePython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到含 CADQuery/OCP 的 Python；请安装：python3 -m pip install cadquery，或在插件设置里填写解释器路径。', durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({ path: filePath })], {
    timeoutMs: 120000,
    maxBuffer: 16 * 1024 * 1024,
    env: childEnv(),
    encoding: 'utf8',
    windowsHide: true,
  })
  const stdout = String(running.stdout || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_STEP_INSPECT_RESULT '))
  if (!line) {
    return { ok: false, output: '', error: 'STEP 识别没有返回结果' + (running.stderr ? '：' + tailText(running.stderr, 600) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_STEP_INSPECT_RESULT '.length)) } catch (error) {
    return { ok: false, output: '', error: '识别结果解析失败：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: 'STEP 识别失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const features = Array.isArray(payload.features) ? payload.features : []
  const lines = [
    'STEP 特征识别：' + path.basename(filePath),
    '· 包围盒：' + (payload.bboxMm || []).map((value) => fmtNumber(value)).join(' × ') + ' mm'
      + '；体积 ' + fmtNumber(payload.volumeMm3) + ' mm³'
      + '；实体 ' + payload.solidCount + '；面 ' + payload.faceCount,
  ]
  if (features.length === 0) lines.push('· 未识别到加工特征（可能是自由曲面件或多实体装配）')
  for (const item of features.slice(0, 24)) {
    const size = []
    if (Number.isFinite(item.diameterMm)) size.push('Ø' + fmtNumber(item.diameterMm))
    if (Array.isArray(item.extentMm)) size.push(item.extentMm.map((value) => fmtNumber(value)).join('×'))
    size.push('深 ' + fmtNumber(item.depthMm))
    lines.push('· ' + (STEP_FEATURE_LABELS[item.class] || item.class) + ' ' + size.join(' ')
      + ' mm · ' + item.faceCount + ' 面 · ' + item.confidence)
  }
  if (features.length > 24) lines.push('· 其余 ' + (features.length - 24) + ' 个特征略')
  const healing = payload.healing
  if (healing && healing.before && healing.after) {
    lines.push('· 几何清理：' + healing.before.faces + ' → ' + healing.after.faces + ' 面（合并 '
      + healing.facesMerged + '），体积 Δ' + fmtNumber(healing.volumeDeltaPct) + '%'
      + '，' + (healing.after.valid ? '合法 ✓' : '不合法 ✗')
      + (healing.accepted ? '' : '；未通过闸门，已用原始几何'))
  }
  for (const warning of payload.warnings || []) lines.push('· 提醒：' + warning)
  lines.push('· 识别基于几何规则（MFCAD++ 2000 件评测：面级准确率 80.2%）；high 可直接用，medium 需复核，low 只作线索。')
  logger.info('STEP 特征识别完成', { file: filePath, features: features.length })
  return { ok: true, output: lines.join('\n'), durationMs: Date.now() - startedAt }
}

/** STEP 几何清理：ShapeFix + 同域合并，输出清理后的 STEP。 */
async function healStepFile(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const target = typeof args.path === 'string' ? args.path.trim() : ''
  if (target === '') return { ok: false, output: '', error: '缺少参数：path（STEP 文件）', durationMs: 0 }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  const filePath = path.isAbsolute(target) ? target : path.resolve(workspacePath || process.cwd(), target)
  if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
    return { ok: false, output: '', error: 'STEP 文件不存在：' + filePath, durationMs: Date.now() - startedAt }
  }
  if (!/\.(step|stp)$/i.test(filePath)) {
    return { ok: false, output: '', error: '只支持 .step/.stp：' + path.basename(filePath), durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== ''
    ? args.outputSubdir
    : 'cad/healed')
  const outDir = path.resolve(workspacePath || process.cwd(), subdir)
  if (workspacePath !== '' && !isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const outputPath = path.join(outDir, path.basename(filePath, path.extname(filePath)) + '-healed.step')
  const scriptPath = path.join(pluginDir, 'host', 'step', 'step_heal.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 step_heal.py', durationMs: Date.now() - startedAt }
  }
  const python = resolvePython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到含 CADQuery/OCP 的 Python；请安装：python3 -m pip install cadquery，或在插件设置里填写解释器路径。', durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({
    path: filePath,
    outputPath,
    toleranceMm: Number.isFinite(Number(args.toleranceMm)) ? Number(args.toleranceMm) : undefined,
  })], {
    timeoutMs: 180000,
    maxBuffer: 16 * 1024 * 1024,
    env: childEnv(),
    encoding: 'utf8',
    windowsHide: true,
  })
  const stdout = String(running.stdout || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_STEP_HEAL_RESULT '))
  if (!line) {
    return { ok: false, output: '', error: '几何清理没有返回结果' + (running.stderr ? '：' + tailText(running.stderr, 600) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_STEP_HEAL_RESULT '.length)) } catch (error) {
    return { ok: false, output: '', error: '清理结果解析失败：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: '几何清理失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const stats = payload.stats || {}
  const lines = [
    'STEP 几何清理：' + path.basename(filePath),
    '· 修复前：' + shapeStatsText(stats.before),
    '· 修复后：' + shapeStatsText(stats.after) + '（体积 Δ' + fmtNumber(stats.volumeDeltaPct) + '%）',
    '· 合并共面/共圆柱碎面 ' + (stats.facesMerged || 0) + ' 个；容差 ' + fmtNumber(stats.toleranceMm) + ' mm',
  ]
  if (stats.accepted === false) lines.push('· 清理未通过闸门（不合法/实体变少/体积漂移超限），已保留原始几何')
  for (const warning of stats.warnings || []) lines.push('· 提醒：' + warning)
  lines.push('· 输出：' + path.relative(workspacePath || process.cwd(), payload.output))
  logger.info('STEP 几何清理完成', { file: filePath, facesMerged: stats.facesMerged })
  return { ok: true, output: lines.join('\n'), durationMs: Date.now() - startedAt }
}

/** 清理前后的形状摘要。 */
function shapeStatsText(stats) {
  if (!stats) return '-'
  return stats.faces + ' 面 / ' + stats.shells + ' 壳 / ' + stats.solids + ' 实体 / '
    + stats.freeEdges + ' 自由边，' + (stats.valid ? '合法 ✓' : '不合法 ✗')
    + '，体积 ' + fmtNumber(stats.volumeMm3) + ' mm³'
}

/** DXF 几何清理：端点吸附、重复/退化实体删除、单位归一，输出清理后的 DXF。 */
async function cleanDxfFile(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const target = typeof args.path === 'string' ? args.path.trim() : ''
  if (target === '') return { ok: false, output: '', error: '缺少参数：path（DXF 文件）', durationMs: 0 }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  const filePath = path.isAbsolute(target) ? target : path.resolve(workspacePath || process.cwd(), target)
  if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
    return { ok: false, output: '', error: 'DXF 文件不存在：' + filePath, durationMs: Date.now() - startedAt }
  }
  if (!/\.dxf$/i.test(filePath)) {
    return { ok: false, output: '', error: '只支持 .dxf（DWG 请先转换）：' + path.basename(filePath), durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== ''
    ? args.outputSubdir
    : 'cad/cleaned')
  const outDir = path.resolve(workspacePath || process.cwd(), subdir)
  if (workspacePath !== '' && !isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const outputPath = path.join(outDir, path.basename(filePath, path.extname(filePath)) + '-clean.dxf')
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'dxf_clean.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 dxf_clean.py', durationMs: Date.now() - startedAt }
  }
  const python = resolveDxfPython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到可导入 ezdxf 的 Python；请安装：python3 -m pip install ezdxf', durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({
    path: filePath,
    outputPath,
    toleranceMm: Number.isFinite(Number(args.toleranceMm)) ? Number(args.toleranceMm) : undefined,
    scaleToMm: args.scaleToMm === true,
  })], {
    timeoutMs: 120000,
    maxBuffer: 16 * 1024 * 1024,
    env: childEnv(),
    encoding: 'utf8',
    windowsHide: true,
  })
  const stdout = String(running.stdout || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DXF_CLEAN_RESULT '))
  if (!line) {
    return { ok: false, output: '', error: 'DXF 清理没有返回结果' + (running.stderr ? '：' + tailText(running.stderr, 600) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_DXF_CLEAN_RESULT '.length)) } catch (error) {
    return { ok: false, output: '', error: '清理结果解析失败：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: 'DXF 清理失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const snapped = payload.snapped || {}
  const units = payload.units || {}
  const removed = payload.removed || {}
  const lines = [
    'DXF 几何清理：' + path.basename(filePath),
    '· 单位：' + (units.name || 'unknown') + '（$INSUNITS=' + units.insunits + '）'
      + (units.applied ? '，已缩放到 mm' : ''),
    '· 实体：' + ((payload.before || {}).entities) + ' → ' + ((payload.after || {}).entities),
    '· 删除重复 ' + (removed.duplicates || 0) + ' 个 / 退化 ' + (removed.degenerate || 0) + ' 个'
      + '；线框开口端点 ' + (snapped.openEndsBefore || 0) + ' → ' + (snapped.openEnds || 0),
    '· 吸附 ' + (snapped.moved || 0) + ' 个端点（' + (snapped.clusters || 0) + ' 簇，最大位移 '
      + fmtNumber(snapped.maxMovedMm) + ' mm）',
  ]
  if ((snapped.nearMissPairs || 0) > 0) {
    lines.push('· 另有 ' + snapped.nearMissPairs + ' 对端点相距 ≤' + fmtNumber(snapped.maxNearMissMm)
      + ' mm；要合并请把 toleranceMm 调到 ' + fmtNumber(snapped.maxNearMissMm) + ' 以上')
  }
  for (const warning of payload.warnings || []) lines.push('· 提醒：' + warning)
  lines.push('· 输出：' + path.relative(workspacePath || process.cwd(), payload.output))
  logger.info('DXF 几何清理完成', { file: filePath, moved: snapped.moved })
  return { ok: true, output: lines.join('\n'), durationMs: Date.now() - startedAt }
}

/** 通用的 DWG/DXF 提取：drawing_dxf.py 的薄封装。 */
async function extractDxfDrawings(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const target = typeof args.path === 'string' ? args.path.trim() : ''
  if (target === '') {
    return { ok: false, output: '', error: '缺少参数：path（DWG/DXF 文件或目录）', durationMs: 0 }
  }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区，无法写入提取结果', durationMs: Date.now() - startedAt }
  }
  if (!fs.existsSync(target)) {
    return { ok: false, output: '', error: '文件或目录不存在：' + target, durationMs: Date.now() - startedAt }
  }
  let files = []
  if (fs.statSync(target).isDirectory()) {
    files = fs.readdirSync(target).filter((name) => /\.(dxf|dwg)$/i.test(name)).sort().slice(0, 30)
  } else {
    files = [target]
  }
  if (files.length === 0) {
    return { ok: false, output: '', error: '目录中没有 .dxf/.dwg 文件', durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_dxf.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 drawing_dxf.py', durationMs: Date.now() - startedAt }
  }
  const python = resolveDxfPython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到可导入 ezdxf 的 Python；请安装：python3 -m pip install ezdxf（DWG 还需要 dwg2dxf / LibreDWG）', durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/vector')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  fs.mkdirSync(outDir, { recursive: true })
  const results = []
  for (const file of files) {
    const filePath = path.isAbsolute(file) ? file : path.resolve(target, file)
    const running = await runProcess(python, [scriptPath, JSON.stringify({
      path: filePath,
      outputDir: outDir,
      clean: args.clean === true,
      toleranceMm: Number.isFinite(Number(args.toleranceMm)) ? Number(args.toleranceMm) : undefined,
    })], {
      timeoutMs: 420000,
      maxBuffer: 32 * 1024 * 1024,
      env: childEnv(),
      encoding: 'utf8',
      windowsHide: true,
    })
    const stdout = String(running.stdout || '')
    const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DXF_RESULT '))
    if (!line) {
      results.push({ file: path.basename(filePath), ok: false, error: tailText(stdout || running.stderr, 500) })
      continue
    }
    try {
      const payload = JSON.parse(line.slice('FABBOX_DXF_RESULT '.length))
      results.push({ file: path.basename(filePath), ...payload })
    } catch (error) {
      results.push({ file: path.basename(filePath), ok: false, error: '结果解析失败：' + String(error) })
    }
  }
  const okCount = results.filter((item) => item.ok === true).length
  const lines = [
    'DWG/DXF 提取完成：成功 ' + okCount + '/' + files.length + ' 个文件。',
    '· 输出目录：' + subdir + '（每文件 <图名>.json）',
  ]
  for (const item of results) {
    if (!item.ok) {
      lines.push('  - ' + item.file + '：失败 ' + String(item.error || '').slice(0, 200))
      continue
    }
    lines.push('  - ' + item.file + '：' + item.views + ' 个视图；比例 ' + JSON.stringify(item.calibration) + (item.warnings && item.warnings.length ? '；warning ' + item.warnings.length + ' 条' : ''))
  }
  logger.info('DWG/DXF 提取完成', { target, files: files.length, ok: okCount })
  return { ok: okCount > 0, output: lines.join('\n'), error: okCount > 0 ? undefined : '全部文件提取失败', durationMs: Date.now() - startedAt }
}

/**
 * 图纸 → 3D 确定性重建：DWG/DXF/PDF（目录或单文件）→ cad-ir/v1 → 重建核心 → STEP/STL/PNG
 * + 2D 重投影 overlay + recon.json / recon-report.md。
 *
 * 与「让模型自由写 CadQuery」严格区分：几何来自图纸提取与重建核心，不靠 LLM 猜；
 * needsReview=true 时只作为待确认结果，工具输出里明确禁止声称已自检/可制造。
 */
async function drawingReconstruct(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区，无法写入重建结果', durationMs: Date.now() - startedAt }
  }
  if (ctx && ctx.permission === 'readonly') {
    return { ok: false, output: '', error: '当前权限模式为只读，无法写入重建结果；请切换到工作区写入模式', durationMs: Date.now() - startedAt }
  }
  const target = typeof args.path === 'string' ? args.path.trim() : ''
  if (target === '') {
    return { ok: false, output: '', error: '缺少参数：path（DWG/DXF/PDF 文件或目录）', durationMs: Date.now() - startedAt }
  }
  const absolute = path.isAbsolute(target)
  const resolved = absolute ? path.resolve(target) : path.resolve(workspacePath, target)
  if (!fs.existsSync(resolved)) {
    return {
      ok: false,
      output: '',
      error: '图纸路径不存在：' + target + '\n下一步：确认路径是工作区相对路径或可读绝对路径；目录请输入包含 .dwg/.dxf/.pdf 的文件夹。',
      durationMs: Date.now() - startedAt,
    }
  }
  if (!absolute) {
    let workspaceRoot = workspacePath
    try { workspaceRoot = fs.realpathSync(workspacePath) } catch {}
    const realTarget = fs.realpathSync(resolved)
    if (!isInside(workspaceRoot, realTarget)) {
      return { ok: false, output: '', error: '相对路径不能超出当前工作区：' + target + '；外部图纸请改用绝对路径（只读输入）。', durationMs: Date.now() - startedAt }
    }
  }
  const stat = fs.statSync(resolved)
  if (!stat.isFile() && !stat.isDirectory()) {
    return { ok: false, output: '', error: '输入不是文件或目录：' + target, durationMs: Date.now() - startedAt }
  }
  const strategy = ['auto', 'profile_extrude', 'multi_view', 'section_sweep', 'revolve'].includes(String(args.strategy || 'auto'))
    ? String(args.strategy || 'auto')
    : 'auto'
  let thickness
  if (args.thickness !== undefined && args.thickness !== null && args.thickness !== '') {
    const value = Number(args.thickness)
    if (!Number.isFinite(value) || value <= 0 || value > 10000) {
      return { ok: false, output: '', error: 'thickness 必须是 0-10000 之间的正数（mm）：' + String(args.thickness), durationMs: Date.now() - startedAt }
    }
    thickness = value
  }
  const formats = Array.isArray(args.formats)
    ? args.formats.map((item) => String(item).trim().toLowerCase()).filter((item) => ['step', 'stl', 'png'].includes(item))
    : ['step', 'stl', 'png']
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/recon')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  try {
    fs.mkdirSync(outDir, { recursive: true })
    fs.accessSync(outDir, fs.constants.W_OK)
  } catch (error) {
    return {
      ok: false,
      output: '',
      error: '工作区输出目录不可写（' + String(error && error.message || error) + '）。请切换到可写工作区，或在 macOS 隐私设置里允许 Fabbox 访问该目录后重试。',
      durationMs: Date.now() - startedAt,
    }
  }
  const python = resolveReconPython(config, logger)
  if (python === null) {
    return {
      ok: false,
      output: '',
      error: '未找到图纸重建依赖环境（需要 cadquery / OCP / ezdxf / numpy / Pillow）。\n下一步：在插件设置里填写 Python 解释器路径，或执行 /opt/anaconda3/bin/python3 -m pip install cadquery ezdxf numpy pillow（PDF 另需 pymupdf）；也可设置环境变量 FABBOX_CADQUERY_PYTHON。',
      durationMs: Date.now() - startedAt,
    }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_reconstruct.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 host/drawing/drawing_reconstruct.py', durationMs: Date.now() - startedAt }
  }
  const timeoutSeconds = Math.min(900, Math.max(120, clampTimeout(config, args)))
  const labCore = (typeof config.reconCorePath === 'string' && config.reconCorePath.trim() !== '')
    ? config.reconCorePath.trim()
    : String(process.env.FABBOX_DRAWING_RECON_CORE || '').trim()
  const request = {
    path: resolved,
    outputDir: outDir,
    strategy,
    formats,
    timeout: timeoutSeconds,
    ...(args.part !== undefined ? { part: args.part } : {}),
    ...(Array.isArray(args.parts) ? { parts: args.parts } : {}),
    ...(thickness !== undefined ? { thickness } : {}),
    ...(labCore !== '' ? { labCore } : {}),
  }
  const run = await runProcess(python, [scriptPath, JSON.stringify(request)], {
    cwd: workspacePath,
    env: childEnv(),
    timeoutMs: (timeoutSeconds + 30) * 1000,
    signal: ctx && ctx.signal,
  })
  if (run.timedOut) {
    return {
      ok: false,
      output: '',
      error: '图纸重建超过 ' + timeoutSeconds + ' 秒被终止。下一步：先对单件图纸运行；大图纸集请按目录/零件分开跑，或传较小的 part 过滤。',
      durationMs: Date.now() - startedAt,
    }
  }
  const payload = readReconResult(run.stdout)
  if (payload === null) {
    return {
      ok: false,
      output: tail(run.stdout, 1200),
      error: '图纸重建脚本没有返回结果（退出码 ' + String(run.code) + '）。\nSTDERR 摘要：' + (tail(run.stderr, 1200) || '（空）') + '\n下一步：先运行 drawing_dxf_extract 确认图纸可解析；扫描件/照片改走 image_cad_ocr + image_cad_to_3d。',
      durationMs: Date.now() - startedAt,
    }
  }
  const parts = Array.isArray(payload.parts) ? payload.parts : []
  const lines = []
  const summary = payload.summary || {}
  lines.push('图纸确定性重建完成：共 ' + (summary.parts || parts.length) + ' 件（成功 ' + (summary.ok || 0) + ' / 失败 ' + (summary.failed || 0) + ' / needsReview ' + (summary.needsReview || 0) + '）；策略 ' + String(strategy) + '。')
  lines.push('说明：几何来自图纸提取 + 重建核心，不靠 LLM 猜几何；needsReview=是 的零件必须人工确认。')
  for (const part of parts) {
    const bbox = Array.isArray(part.bboxMm) ? part.bboxMm.map((value) => Math.round(Number(value) * 100) / 100).join(' × ') + ' mm' : '-'
    if (part.ok) {
      lines.push('· [ok] ' + part.name + '：bbox ' + bbox + '；体积 ' + (part.volumeMm3 !== undefined && part.volumeMm3 !== null ? Math.round(Number(part.volumeMm3) * 10) / 10 + ' mm³' : '-') + '；孔 ' + (part.holeCount === undefined || part.holeCount === null ? '-' : part.holeCount) + '；重投影 IoU ' + (part.iou === undefined || part.iou === null ? '-' : part.iou) + '；needsReview ' + (part.needsReview ? '是' : '否'))
      if (Array.isArray(part.assumptions) && part.assumptions.length > 0) {
        lines.push('  - 假设：' + part.assumptions.join('；'))
      }
      if (part.needsReview && Array.isArray(part.reviewReasons) && part.reviewReasons.length > 0) {
        lines.push('  - 待确认：' + part.reviewReasons.join('；'))
      }
    } else {
      lines.push('· [失败] ' + part.name + '：' + String(part.error || '未知错误'))
      if (part.suggestion) lines.push('  - 建议：' + part.suggestion)
    }
  }
  if (typeof payload.reportPath === 'string') lines.push('· 报告：' + path.relative(workspacePath, payload.reportPath))
  if (typeof payload.reconPath === 'string') lines.push('· 数据：' + path.relative(workspacePath, payload.reconPath))
  if (payload.ok !== true) {
    const firstError = parts.find((part) => part && !part.ok && part.error)
    return {
      ok: false,
      output: lines.join('\n'),
      error: firstError ? String(firstError.error) : '图纸重建失败：所有零件都未产出 3D',
      durationMs: Date.now() - startedAt,
    }
  }
  const deliverables = []
  for (const part of parts) {
    for (const file of Array.isArray(part.files) ? part.files : []) {
      const item = nativeDeliverable(workspacePath, file, '图纸重建 · ' + part.name)
      if (item && !deliverables.some((existing) => existing.path === item.path)) deliverables.push(item)
    }
  }
  logger.info('图纸确定性重建完成', { target: resolved, parts: parts.length, summary, workspace: workspacePath })
  return {
    ok: true,
    output: lines.join('\n'),
    durationMs: Date.now() - startedAt,
    ...(deliverables.length > 0 ? { deliverable: deliverables[0], deliverables } : {}),
  }
}

function readReconResult(stdout) {
  const lines = String(stdout || '').split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const line = lines[index]
    if (!line.startsWith('FABBOX_DRAWING_RECON_RESULT ')) continue
    try {
      return JSON.parse(line.slice('FABBOX_DRAWING_RECON_RESULT '.length))
    } catch {
      return null
    }
  }
  return null
}

/** Phase D：把 STEP 模型投影与图纸视图 PNG 做对比。 */
async function compareDrawingProjection(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区，无法写入对比结果', durationMs: Date.now() - startedAt }
  }
  const stepArg = typeof args.step === 'string' ? args.step.trim() : ''
  const pngArg = typeof args.drawingPng === 'string' ? args.drawingPng.trim() : ''
  if (stepArg === '' || pngArg === '') {
    return { ok: false, output: '', error: '缺少参数：step 与 drawingPng', durationMs: Date.now() - startedAt }
  }
  const step = path.isAbsolute(stepArg) ? stepArg : path.resolve(workspacePath, stepArg)
  const drawingPng = path.isAbsolute(pngArg) ? pngArg : path.resolve(workspacePath, pngArg)
  if (!fs.existsSync(step) || !fs.existsSync(drawingPng)) {
    return { ok: false, output: '', error: 'STEP 或图纸视图 PNG 不存在', durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_compare.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 drawing_compare.py', durationMs: Date.now() - startedAt }
  }
  const python = resolvePython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到可导入 cadquery 的 Python，无法做投影对比', durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/compare')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({
    step,
    drawingPng,
    outputDir: outDir,
    direction: typeof args.direction === 'string' ? args.direction : 'front',
    projectionDir: Array.isArray(args.projectionDir) ? args.projectionDir : undefined,
  })], { timeoutMs: 300000, maxBuffer: 32 * 1024 * 1024, env: childEnv(), encoding: 'utf8', windowsHide: true })
  const stdout = String(running.stdout || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DRAWCOMPARE_RESULT '))
  if (!line) {
    return { ok: false, output: tailText(stdout, 1200), error: '投影对比脚本没有返回结果' + (running.stderr ? '：' + tailText(running.stderr, 800) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_DRAWCOMPARE_RESULT '.length)) } catch (error) {
    return { ok: false, output: '', error: '对比结果无法解析：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: '投影对比失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const metrics = payload.metrics || {}
  const output = [
    '3D → 2D 投影对比完成（阶段 D 原型，视图方向 ' + (payload.direction || 'front') + '）。',
    '· 重叠率 IoU：' + metrics.iou + '；图纸边线覆盖率：' + (metrics.coverageDrawing * 100).toFixed(1) + '%；模型投影覆盖率：' + (metrics.coverageModel * 100).toFixed(1) + '%',
    '· 图纸→模型平均边线距离：' + metrics.chamferDrawingPx + ' px（视图像素）；旋转对齐：' + metrics.rotation + '°',
    '· 输出：' + path.join(subdir, 'overlay.png') + '、' + path.join(subdir, 'compare.json'),
    '注意：指标用于发现明显轮廓偏差，不能替代人工查看 overlay；内部特征/隐藏线未计。',
  ].join('\n')
  logger.info('3D→2D 对比完成', { step, drawingPng, metrics })
  return { ok: true, output, durationMs: Date.now() - startedAt }
}

/** 从图纸页（Phase B）中提取逐视图轮廓与尺寸。 */
async function extractDrawingViews(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const folder = typeof args.path === 'string' ? args.path.trim() : ''
  if (folder === '') {
    return { ok: false, output: '', error: '缺少参数：path（图纸目录绝对路径）', durationMs: 0 }
  }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区，无法写入视图提取结果', durationMs: Date.now() - startedAt }
  }
  if (ctx.permission === 'readonly') {
    return { ok: false, output: '', error: '当前权限为只读，无法写入视图提取结果；请切换到可写权限后重试', durationMs: Date.now() - startedAt }
  }
  if (!fs.existsSync(folder) || !fs.statSync(folder).isDirectory()) {
    return { ok: false, output: '', error: '图纸目录不存在或不是目录：' + folder, durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_views.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 drawing_views.py，无法提取视图', durationMs: Date.now() - startedAt }
  }
  const python = resolveAuditPython(config, logger)
  if (python === null) {
    return { ok: false, output: '', error: '未找到可导入 PyMuPDF 的 Python；请在该 Python 环境执行：python3 -m pip install pymupdf pdfplumber', durationMs: Date.now() - startedAt }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/views')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const files = Array.isArray(args.files) ? args.files.filter((item) => typeof item === 'string' && item.trim() !== '') : []
  const running = await runProcess(python, [scriptPath, JSON.stringify({ path: folder, outputDir: outDir, files })], {
    timeoutMs: 300000,
    maxBuffer: 64 * 1024 * 1024,
    env: childEnv(),
    encoding: 'utf8',
    windowsHide: true,
  })
  const stdout = String(running.stdout || '')
  const stderr = String(running.stderr || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DRAWINGVIEWS_RESULT '))
  if (!line) {
    return { ok: false, output: tailText(stdout, 1500), error: '视图提取脚本没有返回结果' + (stderr.trim() ? '：' + tailText(stderr, 1200) : ''), durationMs: Date.now() - startedAt }
  }
  let payload = null
  try {
    payload = JSON.parse(line.slice('FABBOX_DRAWINGVIEWS_RESULT '.length))
  } catch (error) {
    return { ok: false, output: '', error: '视图提取结果无法解析：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: '视图提取失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const failed = (payload.results || []).filter((item) => item.error)
  const lines = [
    '视图提取完成（阶段 B 原型，按每张图自己的标注比例校准）。',
    '· 处理文件：' + payload.files + ' 张；提取视图：' + payload.views,
    '· 输出目录：' + subdir + '（每图 <图名>.json + <图名>-vN.png）',
  ]
  for (const item of payload.results || []) {
    lines.push('  - ' + item.file + '：' + (item.error ? '失败 ' + String(item.error).slice(0, 160) : item.views + ' 个视图'))
  }
  if (failed.length) lines.push('提示：失败图纸可单独重试或先人工确认；不要用失败结果直接建模。')
  logger.info('图纸视图提取完成', { folder, files: payload.files, views: payload.views })
  return { ok: true, output: lines.join('\n'), durationMs: Date.now() - startedAt }
}

/** 对 PDF 目录运行 drawing_set.py；脚本只读图纸，报告写入会话工作区。 */
async function auditDrawingSet(args, ctx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(ctx)
  const folder = typeof args.path === 'string' ? args.path.trim() : ''
  if (folder === '') {
    return { ok: false, output: '', error: '缺少参数：path（图纸目录绝对路径）', durationMs: 0 }
  }
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  if (workspacePath === '') {
    return { ok: false, output: '', error: '缺少会话工作区，无法写入审计报告', durationMs: Date.now() - startedAt }
  }
  if (ctx.permission === 'readonly') {
    return { ok: false, output: '', error: '当前权限为只读，审计报告无法写入工作区；请切换到可写权限后重试', durationMs: Date.now() - startedAt }
  }
  if (!fs.existsSync(folder) || !fs.statSync(folder).isDirectory()) {
    return { ok: false, output: '', error: '图纸目录不存在或不是目录：' + folder, durationMs: Date.now() - startedAt }
  }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_set.py')
  if (!fs.existsSync(scriptPath)) {
    return { ok: false, output: '', error: '插件缺少 drawing_set.py，无法审计图纸集', durationMs: Date.now() - startedAt }
  }
  const python = resolveAuditPython(config, logger)
  if (python === null) {
    return {
      ok: false,
      output: '',
      error: '未找到可导入 PyMuPDF + pdfplumber 的 Python。请在该 Python 环境执行：python3 -m pip install pymupdf pdfplumber（也可在插件配置里指定 pythonPath）。',
      durationMs: Date.now() - startedAt,
    }
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  }
  const running = await runProcess(python, [scriptPath, JSON.stringify({ path: folder, outputDir: outDir })], {
    timeoutMs: 300000,
    maxBuffer: 64 * 1024 * 1024,
    env: childEnv(),
    encoding: 'utf8',
    windowsHide: true,
  })
  const stdout = String(running.stdout || '')
  const stderr = String(running.stderr || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DRAWINGSET_RESULT '))
  if (!line) {
    return {
      ok: false,
      output: tailText(stdout, 1500),
      error: '图纸集审计脚本没有返回结果' + (stderr.trim() ? '：' + tailText(stderr, 1200) : ''),
      durationMs: Date.now() - startedAt,
    }
  }
  let payload = null
  try {
    payload = JSON.parse(line.slice('FABBOX_DRAWINGSET_RESULT '.length))
  } catch (error) {
    return { ok: false, output: '', error: '图纸集审计结果无法解析：' + String(error), durationMs: Date.now() - startedAt }
  }
  if (!payload || payload.ok !== true) {
    return { ok: false, output: '', error: '图纸集审计失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  }
  const summary = payload.summary || {}
  const output = [
    '图纸集审计完成（阶段 A，只读，未建 3D）。',
    '· 图纸目录：' + payload.folder,
    '· PDF：' + summary.pdfFiles + ' 张；机械件 ' + summary.mechanicalItems + '（零件图覆盖 ' + summary.partsWithDrawings + '，缺图 ' + summary.partsMissingDrawings + '）；外购件 ' + summary.purchasedItems,
    '· BOM 来源：' + summary.bomSources + ' 张；冲突/异常：' + summary.conflicts,
    '· 缺失零件图：' + ((payload.missingDrawings || []).join('、') || '无'),
    '· 报告文件：' + path.join(subdir, 'audit.md') + '、' + path.join(subdir, 'audit.json') + '、' + path.join(subdir, 'bom.json'),
    '下一步：先人工确认缺图/借用件与 BOM 数量，再按零件族逐件建模；不要直接以总成图整体建模。',
  ].join('\n')
  logger.info('图纸集审计完成', { folder, summary })
  return { ok: true, output, durationMs: Date.now() - startedAt }
}

/**
 * 图纸集张数普查：解析标题栏里的“共N张 第M张”，报告每个图号缺哪些页。
 * 缺总成页正是产品模型里显式 ASSUMPTION 条目的依据。
 */
async function runSheetCensus(args, runCtx, config, pluginDir) {
  const startedAt = Date.now()
  const logger = pluginLogger(runCtx || {})
  const workspacePath = runCtx && typeof runCtx.workspacePath === 'string' ? runCtx.workspacePath : ''
  const folder = typeof args.path === 'string' ? args.path.trim() : ''
  if (folder === '') return { ok: false, output: '', error: '缺少参数：path（图纸目录绝对路径）', durationMs: Date.now() - startedAt }
  if (workspacePath === '') return { ok: false, output: '', error: '缺少会话工作区，无法写张次报告', durationMs: Date.now() - startedAt }
  if (runCtx && runCtx.permission === 'readonly') return { ok: false, output: '', error: '当前权限为只读，张次报告无法写入工作区', durationMs: Date.now() - startedAt }
  if (!fs.existsSync(folder) || !fs.statSync(folder).isDirectory()) return { ok: false, output: '', error: '图纸目录不存在或不是目录：' + folder, durationMs: Date.now() - startedAt }
  const scriptPath = path.join(pluginDir, 'host', 'drawing', 'drawing_sheet_census.py')
  if (!fs.existsSync(scriptPath)) return { ok: false, output: '', error: '插件缺少 drawing_sheet_census.py', durationMs: Date.now() - startedAt }
  const python = resolveAuditPython(config, logger)
  if (python === null) return { ok: false, output: '', error: '未找到可导入 PyMuPDF 的 Python', durationMs: Date.now() - startedAt }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/sheet-census')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) return { ok: false, output: '', error: '输出目录越界：' + subdir, durationMs: Date.now() - startedAt }
  fs.mkdirSync(outDir, { recursive: true })
  const request = { path: folder, outputDir: outDir, ...(typeof args.auditJson === 'string' && args.auditJson.trim() !== '' ? { auditJson: args.auditJson.trim() } : {}) }
  const running = await runProcess(python, [scriptPath, JSON.stringify(request)], { timeoutMs: 300000, maxBuffer: 32 * 1024 * 1024, env: childEnv(), encoding: 'utf8', windowsHide: true })
  const stdout = String(running.stdout || '')
  const stderr = String(running.stderr || '')
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_SHEETCENSUS_RESULT '))
  if (!line) return { ok: false, output: tailText(stdout, 2000), error: '张次审计脚本没有返回结果' + (stderr.trim() ? '：' + tailText(stderr, 1200) : ''), durationMs: Date.now() - startedAt }
  let payload = null
  try { payload = JSON.parse(line.slice('FABBOX_SHEETCENSUS_RESULT '.length)) } catch (error) { return { ok: false, output: '', error: '张次审计结果无法解析：' + String(error), durationMs: Date.now() - startedAt } }
  if (!payload || payload.ok !== true) return { ok: false, output: tailText(stdout, 1500), error: '张次审计失败：' + String((payload && payload.error) || '未知错误'), durationMs: Date.now() - startedAt }
  const summary = payload.summary || {}
  const groups = Array.isArray(payload.groups) ? payload.groups : []
  const missing = groups.filter((group) => Array.isArray(group.missingPages) && group.missingPages.length > 0)
  const lines = [
    '图纸张次审计完成。',
    '· 目录：' + folder,
    '· 图号组：' + groups.length + '；含缺页的图号：' + missing.length,
  ]
  for (const group of missing.slice(0, 10)) {
    lines.push('· ' + (group.titleNumber || group.label || '?') + '：共 ' + (group.totalSheets || '?') + ' 张，已有 ' + (Array.isArray(group.presentPages) ? group.presentPages.join(',') : '?') + '，缺页 ' + group.missingPages.join(','))
  }
  if (Array.isArray(payload.unknown) && payload.unknown.length > 0) lines.push('· 无法判定：' + payload.unknown.slice(0, 8).join('、'))
  lines.push('· 报告：' + path.join(subdir, 'sheet-census.json') + '、' + path.join(subdir, 'sheet-census.md'))
  return { ok: true, output: lines.join('\n'), durationMs: Date.now() - startedAt }
}

function tailText(value, max) {
  const text = String(value || '')
  return text.length <= max ? text : text.slice(text.length - max)
}

/** Phase C 原型：由图纸参数驱动的参数化零件模板。 */
function buildAssemblyPlanScript(plan, workspacePath) {
  const parts = Array.isArray(plan && plan.parts) ? plan.parts : []
  if (parts.length === 0) throw new Error('装配计划缺少 parts 数组')
  const lines = [
    'import cadquery as cq',
    '',
    '# generic assembly plan (primitives / STEP imports / linear patterns)',
    'import math',
    'parts = []',
    'labels = []',
    'def add(part, label):',
    '    parts.append(part.val() if hasattr(part, "val") else part)',
    '    labels.append(label)',
  ]
  const emitted = []
  const rotations = []
  const directions = []
  const push = (label, body) => {
    lines.push('_p = ' + body)
    lines.push('add(_p, "' + label.replace(/"/g, '') + '")')
  }
  for (let index = 0; index < parts.length; index += 1) {
    const spec = parts[index] || {}
    const kind = String(spec.kind || 'box').toLowerCase()
    const label = String(spec.label || kind + '-' + (index + 1))
    const position = Array.isArray(spec.position) ? spec.position : [0, 0, 0]
    const rotation = Array.isArray(spec.rotation) ? spec.rotation : [0, 0, 0]
    const count = Math.max(1, Math.round(Number(spec.pattern && spec.pattern.count) || 1))
    const pitch = Array.isArray(spec.pattern && spec.pattern.pitch) ? spec.pattern.pitch : [0, 0, 0]
    const origin = Array.isArray(spec.pattern && spec.pattern.origin) ? spec.pattern.origin : [0, 0, 0]
    for (let repeat = 0; repeat < count; repeat += 1) {
      const pos = [
        Number(position[0]) + Number(origin[0]) + repeat * Number(pitch[0]),
        Number(position[1]) + Number(origin[1]) + repeat * Number(pitch[1]),
        Number(position[2]) + Number(origin[2]) + repeat * Number(pitch[2]),
      ]
      const itemLabel = count > 1 ? label + '-' + (repeat + 1) : label
      if (kind === 'box') {
        const size = Array.isArray(spec.size) ? spec.size : [10, 10, 10]
        lines.push('_p = cq.Workplane("XY").box(' + Number(size[0]) + ', ' + Number(size[1]) + ', ' + Number(size[2]) + ')')
        if (rotation.some((value) => Number(value) !== 0)) {
          lines.push('_p = _p.rotate(cq.Vector(0, 0, 0), cq.Vector(1, 0, 0), ' + Number(rotation[0]) + ')')
          lines.push('_p = _p.rotate(cq.Vector(0, 0, 0), cq.Vector(0, 1, 0), ' + Number(rotation[1]) + ')')
          lines.push('_p = _p.rotate(cq.Vector(0, 0, 0), cq.Vector(0, 0, 1), ' + Number(rotation[2]) + ')')
        }
        lines.push('_p = _p.translate((' + pos.join(', ') + '))')
        lines.push('add(_p, "' + itemLabel.replace(/"/g, '') + '")')
      } else if (kind === 'cylinder') {
        const radius = Number(spec.radius || 5)
        const height = Number(spec.height || 10)
        const direction = Array.isArray(spec.direction) ? spec.direction : [0, 0, 1]
        push(itemLabel, 'cq.Solid.makeCylinder(' + radius + ', ' + height + ', cq.Vector(' + pos.join(', ') + '), cq.Vector(' + direction.join(', ') + '))')
      } else if (kind === 'sphere') {
        const radius = Number(spec.radius || 5)
        push(itemLabel, 'cq.Solid.makeSphere(' + radius + ', cq.Vector(' + pos.join(', ') + '))')
      } else if (kind === 'step') {
        if (typeof spec.path !== 'string' || spec.path.trim() === '') throw new Error('STEP 零件缺少 path：' + label)
        const absolute = path.isAbsolute(spec.path) ? spec.path : path.resolve(workspacePath || '.', spec.path)
        if (!fs.existsSync(absolute)) throw new Error('STEP 零件不存在：' + absolute)
        lines.push('_p = cq.importers.importStep(' + JSON.stringify(absolute) + ').val()')
        if (rotation.some((value) => Number(value) !== 0)) {
          lines.push('_bb0 = _p.BoundingBox()')
          lines.push('_center0 = cq.Vector((_bb0.xmin + _bb0.xmax) / 2, (_bb0.ymin + _bb0.ymax) / 2, (_bb0.zmin + _bb0.zmax) / 2)')
          lines.push('_p = _p.translate(-_center0)')
          lines.push('_p = _p.rotate(cq.Vector(0, 0, 0), cq.Vector(1, 0, 0), ' + Number(rotation[0]) + ')')
          lines.push('_p = _p.rotate(cq.Vector(0, 0, 0), cq.Vector(0, 1, 0), ' + Number(rotation[1]) + ')')
          lines.push('_p = _p.rotate(cq.Vector(0, 0, 0), cq.Vector(0, 0, 1), ' + Number(rotation[2]) + ')')
          lines.push('_p = _p.translate(_center0)')
        }
        lines.push('_p = _p.translate(cq.Vector(' + pos.join(', ') + '))')
        lines.push('add(_p, "' + itemLabel.replace(/"/g, '') + '")')
      } else {
        throw new Error('不支持的装配计划零件类型：' + kind)
      }
      emitted.push(itemLabel)
      rotations.push(rotation.map((value) => Number(value) || 0))
      directions.push(Array.isArray(spec.direction) ? spec.direction.map((value) => Number(value) || 0) : [0, 0, 1])
    }
  }
  lines.push('rotations = ' + JSON.stringify(rotations))
  lines.push('directions = ' + JSON.stringify(directions))
  lines.push('def _dir(name):')
  lines.push('    return cq.Vector({"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}.get(name, (0, 0, 1))[0], {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}.get(name, (0, 0, 1))[1], {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}.get(name, (0, 0, 1))[2])')
  lines.push('def _normal(face):')
  lines.push('    return face.normalAt(0.5, 0.5)[0]')
  lines.push('def _pick_plane(shape, spec):')
  lines.push('    spec = spec or {}')
  lines.push('    target = _dir(str(spec.get("axis", "Z")).upper())')
  lines.push('    candidates = []')
  lines.push('    for face in shape.Faces():')
  lines.push('        if face.geomType() != "PLANE":')
  lines.push('            continue')
  lines.push('        normal = _normal(face)')
  lines.push('        if abs(normal.dot(target)) < 0.9:')
  lines.push('            continue')
  lines.push('        candidates.append(face)')
  lines.push('    if not candidates:')
  lines.push('        return None')
  lines.push('    side = str(spec.get("side", "max")).lower()')
  lines.push('    axis = str(spec.get("axis", "Z")).upper()')
  lines.push('    def coord(face):')
  lines.push('        c = face.Center()')
  lines.push('        return {"X": c.x, "Y": c.y, "Z": c.z}.get(axis, c.z)')
  lines.push('    return max(candidates, key=coord) if side == "max" else min(candidates, key=coord)')
  lines.push('def _pick_cylinder(shape, spec):')
  lines.push('    candidates = [face for face in shape.Faces() if face.geomType() == "CYLINDER"]')
  lines.push('    if not candidates:')
  lines.push('        return None')
  lines.push('    return max(candidates, key=lambda face: face.Area())')
  lines.push('def _cylinder_axis(face):')
  lines.push('    samples = [face.normalAt(0.1, 0.5)[0], face.normalAt(0.4, 0.5)[0], face.normalAt(0.7, 0.5)[0]]')
  lines.push('    axis = samples[0].cross(samples[1])')
  lines.push('    if axis.Length < 1e-9:')
  lines.push('        axis = samples[0].cross(samples[2])')
  lines.push('    return axis.normalized() if axis.Length > 1e-9 else cq.Vector(0, 0, 1)')
  lines.push('def _rotate_between(shape, frm, to):')
  lines.push('    frm = frm.normalized() if frm.Length > 1e-9 else cq.Vector(0, 0, 1)')
  lines.push('    to = to.normalized() if to.Length > 1e-9 else cq.Vector(0, 0, 1)')
  lines.push('    axis = frm.cross(to)')
  lines.push('    if axis.Length < 1e-9:')
  lines.push('        return shape, 0.0')
  lines.push('    angle = math.degrees(math.acos(max(-1.0, min(1.0, frm.dot(to)))))')
  lines.push('    bb = shape.BoundingBox()')
  lines.push('    center = cq.Vector((bb.xmin + bb.xmax) / 2, (bb.ymin + bb.ymax) / 2, (bb.zmin + bb.zmax) / 2)')
  lines.push('    return shape.translate(-center).rotate(cq.Vector(0, 0, 0), axis, angle).translate(center), angle')
  lines.push('mates = ' + JSON.stringify(Array.isArray(plan.mates) ? plan.mates : []))
  lines.push('mates_applied = []')
  lines.push('for mate in mates:')
  lines.push('    try:')
  lines.push('        a_index = labels.index(str(mate.get("a")))')
  lines.push('        b_index = labels.index(str(mate.get("b")))')
  lines.push('    except ValueError:')
  lines.push('        continue')
  lines.push('    axis = str(mate.get("axis", "X")).upper()')
  lines.push('    kind = str(mate.get("type", "align")).lower()')
  lines.push('    offset = float(mate.get("offset", 0.0) or 0.0)')
  lines.push('    if kind in ("center", "align") and axis == "ALL":')
  lines.push('        _ba = parts[a_index].BoundingBox()')
  lines.push('        _bb = parts[b_index].BoundingBox()')
  lines.push('        _dx = ((_ba.xmin + _ba.xmax) / 2 - (_bb.xmin + _bb.xmax) / 2) + offset')
  lines.push('        _dy = (_ba.ymin + _ba.ymax) / 2 - (_bb.ymin + _bb.ymax) / 2')
  lines.push('        _dz = (_ba.zmin + _ba.zmax) / 2 - (_bb.zmin + _bb.zmax) / 2')
  lines.push('        parts[b_index] = parts[b_index].translate(cq.Vector(_dx, _dy, _dz))')
  lines.push('        mates_applied.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": "ALL", "type": "center", "delta": [round(_dx, 3), round(_dy, 3), round(_dz, 3)]})')
  lines.push('        continue')
  lines.push('    if kind in ("plane", "face", "coincident", "distance"):')
  lines.push('        fa = _pick_plane(parts[a_index], mate.get("faceA"))')
  lines.push('        fb = _pick_plane(parts[b_index], mate.get("faceB"))')
  lines.push('        if fa is not None and fb is not None:')
  lines.push('            na = _normal(fa)')
  lines.push('            nb = _normal(fb)')
  lines.push('            target_normal = na if mate.get("opposite", True) is False else na.multiply(-1)')
  lines.push('            parts[b_index], angle = _rotate_between(parts[b_index], nb, target_normal)')
  lines.push('            fb = _pick_plane(parts[b_index], mate.get("faceB")) or fb')
  lines.push('            delta = (fa.Center() - fb.Center()).dot(na) - offset')
  lines.push('            parts[b_index] = parts[b_index].translate(na.multiply(delta))')
  lines.push('            mates_applied.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": "FACE", "type": "plane", "delta": round(delta, 3), "deltaDeg": round(angle, 3)})')
  lines.push('            continue')
  lines.push('    if kind == "concentric":')
  lines.push('        fa = _pick_cylinder(parts[a_index], mate.get("faceA"))')
  lines.push('        fb = _pick_cylinder(parts[b_index], mate.get("faceB"))')
  lines.push('        if fa is not None and fb is not None:')
  lines.push('            aa = _cylinder_axis(fa)')
  lines.push('            ab = _cylinder_axis(fb)')
  lines.push('            parts[b_index], angle = _rotate_between(parts[b_index], ab, aa)')
  lines.push('            fb = _pick_cylinder(parts[b_index], mate.get("faceB")) or fb')
  lines.push('            ca = fa.Center()')
  lines.push('            cb = fb.Center()')
  lines.push('            vector = ca.sub(cb)')
  lines.push('            perp = vector.sub(aa.multiply(vector.dot(aa)))')
  lines.push('            parts[b_index] = parts[b_index].translate(perp)')
  lines.push('            mates_applied.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": "AXIS", "type": "concentric", "delta": round(perp.Length, 3), "deltaDeg": round(angle, 3)})')
  lines.push('            continue')
  lines.push('    if kind == "axis":')
  lines.push('        va = cq.Vector(directions[a_index][0], directions[a_index][1], directions[a_index][2])')
  lines.push('        vb = cq.Vector(directions[b_index][0], directions[b_index][1], directions[b_index][2])')
  lines.push('        cross = va.cross(vb)')
  lines.push('        if cross.Length > 1e-9 and va.Length > 1e-9 and vb.Length > 1e-9:')
  lines.push('            angle = math.degrees(math.acos(max(-1.0, min(1.0, va.dot(vb) / (va.Length * vb.Length)))))')
  lines.push('            _bb = parts[b_index].BoundingBox()')
  lines.push('            _center = cq.Vector((_bb.xmin + _bb.xmax) / 2, (_bb.ymin + _bb.ymax) / 2, (_bb.zmin + _bb.zmax) / 2)')
  lines.push('            parts[b_index] = parts[b_index].translate(-_center).rotate(cq.Vector(0, 0, 0), cross, angle).translate(_center)')
  lines.push('            directions[b_index] = directions[a_index]')
  lines.push('            mates_applied.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": axis, "type": "axis", "deltaDeg": round(angle, 3)})')
  lines.push('        continue')
  lines.push('    if kind in ("angle", "parallel"):')
  lines.push('        axis_index = {"X": 0, "Y": 1, "Z": 2}.get(axis, 0)')
  lines.push('        target = 0.0 if kind == "parallel" else offset')
  lines.push('        current = rotations[b_index][axis_index] - rotations[a_index][axis_index]')
  lines.push('        delta = target - current')
  lines.push('        _bb = parts[b_index].BoundingBox()')
  lines.push('        _center = cq.Vector((_bb.xmin + _bb.xmax) / 2, (_bb.ymin + _bb.ymax) / 2, (_bb.zmin + _bb.zmax) / 2)')
  lines.push('        axis_vector = {"X": cq.Vector(1, 0, 0), "Y": cq.Vector(0, 1, 0), "Z": cq.Vector(0, 0, 1)}[axis]')
  lines.push('        parts[b_index] = parts[b_index].translate(-_center).rotate(cq.Vector(0, 0, 0), axis_vector, delta).translate(_center)')
  lines.push('        rotations[b_index][axis_index] += delta')
  lines.push('        mates_applied.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": axis, "type": kind, "deltaDeg": round(delta, 3)})')
  lines.push('        continue')
  lines.push('    ba = parts[a_index].BoundingBox()')
  lines.push('    bb = parts[b_index].BoundingBox()')
  lines.push('    if axis == "X":')
  lines.push('        amin, amax, bmin, bmax = ba.xmin, ba.xmax, bb.xmin, bb.xmax')
  lines.push('    elif axis == "Y":')
  lines.push('        amin, amax, bmin, bmax = ba.ymin, ba.ymax, bb.ymin, bb.ymax')
  lines.push('    else:')
  lines.push('        amin, amax, bmin, bmax = ba.zmin, ba.zmax, bb.zmin, bb.zmax')
  lines.push('    if kind == "align":')
  lines.push('        delta = ((amin + amax) / 2 - (bmin + bmax) / 2) + offset')
  lines.push('    else:')
  lines.push('        target = offset')
  lines.push('        if amin >= bmax:')
  lines.push('            gap = amin - bmax')
  lines.push('            delta = gap - target')
  lines.push('        elif bmin >= amax:')
  lines.push('            gap = bmin - amax')
  lines.push('            delta = target - gap')
  lines.push('        else:')
  lines.push('            delta = target')
  lines.push('    if axis == "X":')
  lines.push('        parts[b_index] = parts[b_index].translate(cq.Vector(delta, 0, 0))')
  lines.push('    elif axis == "Y":')
  lines.push('        parts[b_index] = parts[b_index].translate(cq.Vector(0, delta, 0))')
  lines.push('    else:')
  lines.push('        parts[b_index] = parts[b_index].translate(cq.Vector(0, 0, delta))')
  lines.push('    mates_applied.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": axis, "type": kind, "delta": round(delta, 3)})')
  lines.push('mate_residuals = []')
  lines.push('for mate in mates:')
  lines.push('    try:')
  lines.push('        a_index = labels.index(str(mate.get("a")))')
  lines.push('        b_index = labels.index(str(mate.get("b")))')
  lines.push('    except ValueError:')
  lines.push('        continue')
  lines.push('    axis = str(mate.get("axis", "X")).upper()')
  lines.push('    kind = str(mate.get("type", "align")).lower()')
  lines.push('    offset = float(mate.get("offset", 0.0) or 0.0)')
  lines.push('    ba = parts[a_index].BoundingBox()')
  lines.push('    bb = parts[b_index].BoundingBox()')
  lines.push('    if kind in ("center", "align") and axis == "ALL":')
  lines.push('        residual = max(abs((ba.xmin + ba.xmax) / 2 - (bb.xmin + bb.xmax) / 2 - offset), abs((ba.ymin + ba.ymax) / 2 - (bb.ymin + bb.ymax) / 2), abs((ba.zmin + ba.zmax) / 2 - (bb.zmin + bb.zmax) / 2))')
  lines.push('    elif kind in ("angle", "parallel"):')
  lines.push('        axis_index = {"X": 0, "Y": 1, "Z": 2}.get(axis, 0)')
  lines.push('        target = 0.0 if kind == "parallel" else offset')
  lines.push('        residual = abs((rotations[b_index][axis_index] - rotations[a_index][axis_index]) - target)')
  lines.push('    else:')
  lines.push('        if axis == "X":')
  lines.push('            amin, amax, bmin, bmax = ba.xmin, ba.xmax, bb.xmin, bb.xmax')
  lines.push('        elif axis == "Y":')
  lines.push('            amin, amax, bmin, bmax = ba.ymin, ba.ymax, bb.ymin, bb.ymax')
  lines.push('        else:')
  lines.push('            amin, amax, bmin, bmax = ba.zmin, ba.zmax, bb.zmin, bb.zmax')
  lines.push('        if amin >= bmax:')
  lines.push('            gap = amin - bmax')
  lines.push('        elif bmin >= amax:')
  lines.push('            gap = bmin - amax')
  lines.push('        else:')
  lines.push('            gap = 0.0')
  lines.push('        residual = abs(gap - offset)')
  lines.push('    mate_residuals.append({"a": str(mate.get("a")), "b": str(mate.get("b")), "axis": axis, "type": kind, "residual": round(residual, 3)})')
  lines.push('result = cq.Workplane().add(cq.Compound.makeCompound(parts))')
  lines.push('_bb = result.val().BoundingBox()')
  lines.push('_vol = sum(p.Volume() for p in parts)')
  lines.push('overlaps = 0')
  lines.push('samples = []')
  lines.push('boxes = [p.BoundingBox() for p in parts]')
  lines.push('for i in range(len(boxes)):')
  lines.push('    for j in range(i + 1, len(boxes)):')
  lines.push('        a, b = boxes[i], boxes[j]')
  lines.push('        if a.xmin < b.xmax and b.xmin < a.xmax and a.ymin < b.ymax and b.ymin < a.ymax and a.zmin < b.zmax and b.zmin < a.zmax:')
  lines.push('            overlaps += 1')
  lines.push('            if len(samples) < 12:')
  lines.push('                samples.append(labels[i] + "/" + labels[j])')
  lines.push('allowed_pairs = ' + JSON.stringify(Array.isArray(plan.allowedIntersections) ? plan.allowedIntersections : []))
  lines.push('clearance_threshold = ' + Number(plan.clearanceThreshold || 0.5))
  lines.push('clearance_pairs = []')
  lines.push('intersection_tolerance = ' + Number(plan.intersectionTolerance || 1))
  lines.push('import fnmatch')
  lines.push('def pair_allowed(a, b):')
  lines.push('    for pair in allowed_pairs:')
  lines.push('        if len(pair) < 2:')
  lines.push('            continue')
  lines.push('        x, y = str(pair[0]), str(pair[1])')
  lines.push('        if (fnmatch.fnmatch(a, x) and fnmatch.fnmatch(b, y)) or (fnmatch.fnmatch(a, y) and fnmatch.fnmatch(b, x)):')
  lines.push('            return True')
  lines.push('    return False')
  lines.push('intersections = []')
  lines.push('unexpected = []')
  lines.push('checked = 0')
  lines.push('for i in range(len(boxes)):')
  lines.push('    for j in range(i + 1, len(boxes)):')
  lines.push('        a, b = boxes[i], boxes[j]')
  lines.push('        if not (a.xmin < b.xmax and b.xmin < a.xmax and a.ymin < b.ymax and b.ymin < a.ymax and a.zmin < b.zmax and b.zmin < a.zmax):')
  lines.push('            gap_x = max(0.0, a.xmin - b.xmax, b.xmin - a.xmax)')
  lines.push('            gap_y = max(0.0, a.ymin - b.ymax, b.ymin - a.ymax)')
  lines.push('            gap_z = max(0.0, a.zmin - b.zmax, b.zmin - a.zmax)')
  lines.push('            gap = (gap_x * gap_x + gap_y * gap_y + gap_z * gap_z) ** 0.5')
  lines.push('            if gap <= clearance_threshold:')
  lines.push('                clearance_pairs.append({"a": labels[i], "b": labels[j], "gap": round(gap, 3)})')
  lines.push('            continue')
  lines.push('        if checked >= 400:')
  lines.push('            break')
  lines.push('        checked += 1')
  lines.push('        try:')
  lines.push('            common = parts[i].intersect(parts[j])')
  lines.push('            volume = common.Volume() if common is not None else 0')
  lines.push('        except Exception:')
  lines.push('            volume = 0')
  lines.push('        if volume > intersection_tolerance:')
  lines.push('            entry = {"a": labels[i], "b": labels[j], "volume": round(volume, 2)}')
  lines.push('            intersections.append(entry)')
  lines.push('            if not pair_allowed(labels[i], labels[j]):')
  lines.push('                unexpected.append(entry)')
  const targetBbox = Array.isArray(plan.targetBbox) && plan.targetBbox.length === 3 ? plan.targetBbox.map(Number) : null
  lines.push('target = ' + (targetBbox ? JSON.stringify(targetBbox) : 'None'))
  lines.push('diff = None')
  lines.push('if target:')
  lines.push('    diff = [round(_bb.xlen - target[0], 2), round(_bb.ylen - target[1], 2), round(_bb.zlen - target[2], 2)]')
  lines.push('import json')
  lines.push('with open("assembly-report.json", "w", encoding="utf-8") as handle:')
  lines.push('    json.dump({"bbox": [round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2)], "volume": round(_vol, 1), "aabbOverlaps": overlaps, "samplePairs": samples, "booleanIntersections": len(intersections), "unexpectedIntersections": len(unexpected), "unexpectedSamples": unexpected[:12], "checkedPairs": checked, "clearancePairs": len(clearance_pairs), "clearanceSamples": clearance_pairs[:12], "matesApplied": mates_applied, "matesResidual": mate_residuals, "targetDiff": diff}, handle, ensure_ascii=False)')
  let scriptText = lines.join('\n')
  const mateStart = scriptText.indexOf('mates = [')
  const residualStart = scriptText.indexOf('mate_residuals = []')
  if (mateStart >= 0 && residualStart > mateStart) {
    const block = scriptText.slice(mateStart, residualStart)
    const firstLineEnd = block.indexOf('\n')
    const matesDeclaration = firstLineEnd >= 0 ? block.slice(0, firstLineEnd) : block
    const restBlock = firstLineEnd >= 0 ? block.slice(firstLineEnd + 1) : ''
    const indented = restBlock.split('\n').map((line) => (line.trim() === '' ? line : '    ' + line)).join('\n')
    scriptText = scriptText.slice(0, mateStart)
      + matesDeclaration + '\n'
      + 'def _apply_mates():\n'
      + '    global mates_applied, rotations, directions, parts\n'
      + indented
      + '\nfor _pass in range(3):\n'
      + '    _apply_mates()\n'
      + scriptText.slice(residualStart)
  }
  return scriptText
}

function buildTotalAssemblyScript(params) {
  const width = numberParam(params, 'width', 235)
  const height = numberParam(params, 'height', 238)
  const overallDepth = numberParam(params, 'overallDepth', 60.9)
  const headerWidth = numberParam(params, 'headerWidth', 20.5)
  const headerDepth = numberParam(params, 'headerDepth', 18.55)
  const tubeCount = Math.max(1, Math.round(numberParam(params, 'tubeCount', 37)))
  const tubeLength = numberParam(params, 'tubeLength', 212)
  const tubeWidth = numberParam(params, 'tubeWidth', 16.7)
  const tubeThickness = numberParam(params, 'tubeThickness', 1.7)
  const tubePitch = numberParam(params, 'tubePitch', 6.2)
  const finCount = Math.max(0, Math.round(numberParam(params, 'finCount', 38)))
  const finLength = numberParam(params, 'finLength', 192.4)
  const finDepth = numberParam(params, 'finDepth', 18)
  const finThickness = numberParam(params, 'finThickness', 0.1)
  const sidePlateLength = numberParam(params, 'sidePlateLength', 202)
  const sidePlateHeight = numberParam(params, 'sidePlateHeight', 24)
  const sidePlateThickness = numberParam(params, 'sidePlateThickness', 1.2)
  const pipeHeight = numberParam(params, 'pipeHeight', 246.65)
  const inletRadius = numberParam(params, 'inletRadius', 6.35)
  const outletRadius = numberParam(params, 'outletRadius', 8)
  const pipes = Array.isArray(params && params.pipes) ? params.pipes : [
    { label: 'inlet-pipe', radius: inletRadius, y: 22, points: [[-68, -112], [-68, -34], [92, 78], [108, 86]] },
    { label: 'outlet-pipe', radius: outletRadius, y: 22, points: [[108, -45], [-28, -45], [-45, -62], [-40, -100], [-68, -112]] },
  ]
  return [
    'import cadquery as cq',
    '',
    '# total assembly prototype: two cores A/B + edge plates + end caps + pipe stubs',
    'width = ' + width,
    'height = ' + height,
    'overall_depth = ' + overallDepth,
    'header_w = ' + headerWidth,
    'header_d = ' + headerDepth,
    'tube_count = ' + tubeCount,
    'tube_len = ' + tubeLength,
    'tube_w = ' + tubeWidth,
    'tube_t = ' + tubeThickness,
    'tube_pitch = ' + tubePitch,
    'fin_count = ' + finCount,
    'fin_len = ' + finLength,
    'fin_d = ' + finDepth,
    'fin_t = ' + finThickness,
    'side_len = ' + sidePlateLength,
    'side_h = ' + sidePlateHeight,
    'side_t = ' + sidePlateThickness,
    'pipe_h = ' + pipeHeight,
    'inlet_r = ' + inletRadius,
    'outlet_r = ' + outletRadius,
    'parts = []',
    'labels = []',
    'header_x = width / 2 - header_w / 2',
    'core_depth = 37.5',
    'core_offset = overall_depth / 2 - core_depth / 2',
    'start_z = -(tube_count - 1) * tube_pitch / 2',
    'def add(part, label):',
    '    parts.append(part.val() if hasattr(part, "val") else part)',
    '    labels.append(label)',
    'for core_index, y_off in enumerate((core_offset, -core_offset)):',
    '    tag = "coreA" if core_index == 0 else "coreB"',
    '    for sx in (-1, 1):',
    '        add(cq.Workplane("XY").box(header_w, header_d, height).translate((sx * header_x, y_off, 0)), tag + "-header")',
    '    for i in range(tube_count):',
    '        z = start_z + i * tube_pitch',
    '        add(cq.Workplane("XY").box(tube_len, tube_w, tube_t).translate((0, y_off, z)), tag + "-tube")',
    '    for i in range(fin_count):',
    '        z = start_z - tube_pitch / 2 + i * tube_pitch',
    '        add(cq.Workplane("XY").box(fin_len, fin_d, fin_t).translate((0, y_off, z)), tag + "-fin")',
    '    for sy in (-1, 1):',
    '        for sz in (-1, 1):',
    '            add(cq.Workplane("XY").box(side_len, side_t, side_h).translate((0, y_off + sy * (core_depth / 2 - side_t / 2), sz * (height / 2 - side_h / 2))), tag + "-side")',
    '# edge plates at four corners',
    'for sx in (-1, 1):',
    '    for sz in (-1, 1):',
    '        add(cq.Workplane("XY").box(44, 2, 30).translate((sx * (width / 2 - 22), 0, sz * (height / 2 - 15))), "edge-plate")',
    '# end caps on header ends',
    'for sx in (-1, 1):',
    '    for sz in (-1, 1):',
    '        add(cq.Workplane("XY").box(54, 25, 1.2).translate((sx * (width / 2 - 27), 0, sz * (height / 2 - 0.6))), "end-cap")',
    '# simplified inlet/outlet pipe stubs reaching the total drawing height (both ends)',
    'top_base = height / 2 - 2',
    'top_ext = pipe_h / 2 - top_base',
    'add(cq.Workplane("XY").circle(inlet_r).extrude(top_ext).translate((width * 0.25, 0, top_base)), "inlet-stub-top")',
    'add(cq.Workplane("XY").circle(outlet_r).extrude(top_ext).translate((width * 0.42, 0, top_base)), "outlet-stub-top")',
    'add(cq.Workplane("XY").circle(inlet_r).extrude(-top_ext).translate((width * 0.25, 0, -top_base)), "inlet-stub-bottom")',
    'add(cq.Workplane("XY").circle(outlet_r).extrude(-top_ext).translate((width * 0.42, 0, -top_base)), "outlet-stub-bottom")',
    '# real-looking pipe routes (polyline cylinders + elbow spheres) from 00-00 front view',
    'pipe_specs = ' + JSON.stringify(pipes),
    'from cadquery import Vector',
    'for pipe in pipe_specs:',
    '    pts = [Vector(float(px), float(pipe.get("y", 22)), float(pz)) for px, pz in pipe["points"]]',
    '    r = float(pipe.get("radius", 8))',
    '    for i in range(len(pts) - 1):',
    '        seg = pts[i + 1] - pts[i]',
    '        if seg.Length < 1e-6:',
    '            continue',
    '        cyl = cq.Solid.makeCylinder(r, seg.Length, pts[i], seg.normalized())',
    '        add(cyl, pipe.get("label", "pipe"))',
    '    for pt in pts:',
    '        add(cq.Solid.makeSphere(r, pt), pipe.get("label", "pipe"))',
    'result = cq.Workplane().add(cq.Compound.makeCompound(parts))',
    '_bb = result.val().BoundingBox()',
    '_vol = sum(p.Volume() for p in parts)',
    'overlaps = 0',
    'samples = []',
    'boxes = [p.BoundingBox() for p in parts]',
    'for i in range(len(boxes)):',
    '    for j in range(i + 1, len(boxes)):',
    '        a, b = boxes[i], boxes[j]',
    '        if a.xmin < b.xmax and b.xmin < a.xmax and a.ymin < b.ymax and b.ymin < a.ymax and a.zmin < b.zmax and b.zmin < a.zmax:',
    '            overlaps += 1',
    '            if len(samples) < 8:',
    '                samples.append(labels[i] + "/" + labels[j])',
    'print("TOTAL_CHECK", round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2), round(_vol, 1), overlaps, samples)',
    'import json',
    'with open("assembly-report.json", "w", encoding="utf-8") as handle:',
    '    json.dump({"bbox": [round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2)], "volume": round(_vol, 1), "aabbOverlaps": overlaps, "samplePairs": samples}, handle, ensure_ascii=False)',
  ].join('\n')
}

function buildCoreAssemblyScript(params) {
  const width = numberParam(params, 'width', 235)
  const height = numberParam(params, 'height', 238)
  const headerWidth = numberParam(params, 'headerWidth', 20.5)
  const headerDepth = numberParam(params, 'headerDepth', 18.55)
  const headerHeight = numberParam(params, 'headerHeight', height)
  const tubeCount = Math.max(1, Math.round(numberParam(params, 'tubeCount', 37)))
  const tubeLength = numberParam(params, 'tubeLength', 212)
  const tubeWidth = numberParam(params, 'tubeWidth', 16.7)
  const tubeThickness = numberParam(params, 'tubeThickness', 1.7)
  const tubePitch = numberParam(params, 'tubePitch', 6.2)
  const finCount = Math.max(0, Math.round(numberParam(params, 'finCount', 38)))
  const finLength = numberParam(params, 'finLength', 192.4)
  const finDepth = numberParam(params, 'finDepth', 18)
  const finThickness = numberParam(params, 'finThickness', 0.1)
  const sidePlateLength = numberParam(params, 'sidePlateLength', 202)
  const sidePlateHeight = numberParam(params, 'sidePlateHeight', 24)
  const sidePlateThickness = numberParam(params, 'sidePlateThickness', 1.2)
  const overallDepth = numberParam(params, 'overallDepth', 37.5)
  return [
    'import cadquery as cq',
    '',
    '# simplified core A: headers + flat tubes + fins + side plates (assembly placement prototype)',
    'width = ' + width,
    'height = ' + height,
    'header_w = ' + headerWidth,
    'header_d = ' + headerDepth,
    'header_h = ' + headerHeight,
    'tube_count = ' + tubeCount,
    'tube_len = ' + tubeLength,
    'tube_w = ' + tubeWidth,
    'tube_t = ' + tubeThickness,
    'tube_pitch = ' + tubePitch,
    'fin_count = ' + finCount,
    'fin_len = ' + finLength,
    'fin_d = ' + finDepth,
    'fin_t = ' + finThickness,
    'side_len = ' + sidePlateLength,
    'side_h = ' + sidePlateHeight,
    'side_t = ' + sidePlateThickness,
    'overall_depth = ' + overallDepth,
    'parts = []',
    'header_x = width / 2 - header_w / 2',
    'for sx in (-1, 1):',
    '    parts.append(cq.Workplane("XY").box(header_w, header_d, header_h).translate((sx * header_x, 0, 0)).val())',
    'start_z = -(tube_count - 1) * tube_pitch / 2',
    'for i in range(tube_count):',
    '    z = start_z + i * tube_pitch',
    '    parts.append(cq.Workplane("XY").box(tube_len, tube_w, tube_t).translate((0, 0, z)).val())',
    'for i in range(fin_count):',
    '    z = start_z - tube_pitch / 2 + i * tube_pitch',
    '    parts.append(cq.Workplane("XY").box(fin_len, fin_d, fin_t).translate((0, 0, z)).val())',
    'for sy in (-1, 1):',
    '    for sz in (-1, 1):',
    '        parts.append(cq.Workplane("XY").box(side_len, side_t, side_h).translate((0, sy * (overall_depth / 2 - side_t / 2), sz * (height / 2 - side_h / 2))).val())',
    'result = cq.Workplane().add(cq.Compound.makeCompound(parts))',
    '_bb = result.val().BoundingBox()',
    '_vol = sum(p.Volume() for p in parts)',
    'print("ASSEMBLY_CHECK", round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2), round(_vol, 1))',
  ].join('\n')
}

/** 从 Phase-B 的 views JSON 推导通用候选零件方案（不含产品专属规则）。 */
function inferPartPlan(args, ctx) {
  const startedAt = Date.now()
  const workspacePath = ctx && typeof ctx.workspacePath === 'string' ? ctx.workspacePath : ''
  const rawPath = typeof args.viewsJson === 'string' ? args.viewsJson.trim() : ''
  if (!workspacePath || rawPath === '') {
    return { ok: false, output: '', error: '需要 workspace 与 viewsJson（阶段 B 生成的视图 JSON）', durationMs: Date.now() - startedAt }
  }
  const filePath = path.isAbsolute(rawPath) ? rawPath : path.resolve(workspacePath, rawPath)
  if (!fs.existsSync(filePath)) {
    return { ok: false, output: '', error: '视图 JSON 不存在：' + filePath, durationMs: Date.now() - startedAt }
  }
  let payload = null
  try { payload = JSON.parse(fs.readFileSync(filePath, 'utf8')) } catch (error) {
    return { ok: false, output: '', error: '视图 JSON 解析失败：' + String(error), durationMs: Date.now() - startedAt }
  }
  const views = Array.isArray(payload.views) ? payload.views : []
  if (views.length === 0) {
    return { ok: false, output: '', error: '视图 JSON 里没有 views', durationMs: Date.now() - startedAt }
  }
  const dims = []
  for (const view of views) {
    const w = Number(view.widthMm), h = Number(view.heightMm)
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) dims.push({ w, h, area: w * h, index: view.index })
  }
  if (dims.length === 0) {
    return { ok: false, output: '', error: '视图尺寸无效', durationMs: Date.now() - startedAt }
  }
  dims.sort((a, b) => b.area - a.area)
  const largest = dims[0]
  const uniqueSizes = []
  for (const dim of dims) {
    for (const value of [dim.w, dim.h]) {
      if (!uniqueSizes.some((existing) => Math.abs(existing - value) < 0.8)) uniqueSizes.push(value)
    }
  }
  uniqueSizes.sort((a, b) => a - b)
  const material = typeof args.material === 'string' ? args.material : ''
  const materialThickness = /(?:^|[^A-Za-z])T\s*([0-9]+(?:\.[0-9]+)?)/i.exec(material)
  const thickness = Number(args.thickness) > 0 ? Number(args.thickness) : (materialThickness ? Number(materialThickness[1]) : 0)
  const weightG = Number(args.weightG) > 0 ? Number(args.weightG) : 0
  const density = Number(args.density) > 0 ? Number(args.density) : 2.7
  const notes = []
  if (!thickness) notes.push('未提供厚度/材料中的 T 值，平板/折弯板候选的 thickness 需人工确认')
  const candidates = []
  // 平板候选：最大视图轮廓 + 材料厚度
  candidates.push({
    template: 'flat_plate',
    confidence: thickness > 0 ? 0.7 : 0.4,
    params: {
      width: Math.round(largest.w * 10) / 10,
      height: Math.round(largest.h * 10) / 10,
      thickness: thickness || 1.2,
      cornerRadius: 0,
      density,
      ...(weightG > 0 ? { targetMass: weightG } : {}),
    },
    notes: ['按最大视图的外包尺寸；孔/槽/圆角需要从视图 texts/segments 再补充'],
  })
  // 管件候选：长度取最大尺寸，截面取其余不同尺寸
  if (uniqueSizes.length >= 3) {
    const length = Math.max(...uniqueSizes)
    const cross = uniqueSizes.filter((value) => value < length * 0.5).slice(0, 2)
    if (cross.length >= 2 && length / Math.min(...cross) >= 3) {
      const tubeW = Math.max(...cross)
      const tubeH = Math.min(...cross)
      let wall = 1.0
      if (weightG > 0 && length > 0) {
        const volume = weightG / density * 1000 // 体积，单位 mm³
        const area = volume / length
        const s = tubeW + tubeH
        const disc = s * s - 4 * area
        if (disc > 0) {
          const solved = (s - Math.sqrt(disc)) / 2
          if (solved > 0.1 && solved < Math.min(tubeW, tubeH) / 2) {
            wall = Math.round(solved * 100) / 100
            notes.push('壁厚由 BOM 重量/密度反推：' + wall + ' mm')
          }
        }
      }
      candidates.push({
        template: 'rect_tube',
        confidence: 0.65,
        params: { width: Math.round(tubeW * 10) / 10, height: Math.round(tubeH * 10) / 10, length: Math.round(length * 10) / 10, wall, density, ...(weightG > 0 ? { targetMass: weightG } : {}) },
        notes: ['按“最长尺寸 + 两个截面尺寸”推断；槽/孔数量需从图纸 dimensions 再补充'],
      })
    }
  }
  // 看到小折边尺寸且厚度已知时，加入折弯板候选
  if (thickness > 0 && uniqueSizes.length >= 3) {
    const maybeFlange = uniqueSizes.find((value) => value > thickness * 1.5 && value < largest.w * 0.5)
    if (maybeFlange) {
      candidates.push({
        template: 'bent_plate',
        confidence: 0.35,
        params: {
          width: Math.round(largest.w * 10) / 10,
          height: Math.round(largest.h * 10) / 10,
          thickness,
          flange: Math.round(maybeFlange * 10) / 10,
          fillet: 0,
          density,
          ...(weightG > 0 ? { targetMass: weightG } : {}),
        },
        notes: ['折弯板候选为低置信度：flange 取视图中较小的第三尺寸，需按侧视图确认折边/圆角'],
      })
    }
  }
  const plan = {
    source: filePath,
    file: payload.file || path.basename(filePath),
    views: views.length,
    material,
    weightG: weightG || null,
    candidates,
    notes,
    createdAt: Date.now(),
  }
  const subdir = safeSubdir(typeof args.outputSubdir === 'string' && args.outputSubdir.trim() !== '' ? args.outputSubdir : 'drawing-set/part-plans')
  const outDir = path.resolve(workspacePath, subdir)
  if (!isInside(workspacePath, outDir)) {
    return { ok: false, output: '', error: '输出目录越界', durationMs: Date.now() - startedAt }
  }
  fs.mkdirSync(outDir, { recursive: true })
  const stem = safeName(args.name || payload.file || path.basename(filePath, '.json')).replace(/\.json$/i, '')
  const outPath = path.join(outDir, stem + '.plan.json')
  fs.writeFileSync(outPath, JSON.stringify(plan, null, 2), 'utf8')
  const lines = [
    '阶段 B 视图 → 零件计划候选（通用启发式，需人工/Agent 复核）：' + payload.file,
    '· 视图数：' + views.length + '；最大视图：' + largest.w + ' × ' + largest.h + ' mm',
    '· 候选数：' + candidates.length,
  ]
  for (const candidate of candidates) {
    lines.push('  - ' + candidate.template + '（置信度 ' + candidate.confidence + '）：' + JSON.stringify(candidate.params))
  }
  for (const note of notes) lines.push('  · ' + note)
  lines.push('· 计划文件：' + path.relative(workspacePath, outPath))
  loggerInfoPlaceholder(ctx, '零件计划候选生成', { file: payload.file, candidates: candidates.length })
  return { ok: true, output: lines.join('\n'), durationMs: Date.now() - startedAt }
}

function loggerInfoPlaceholder(ctx, message, extra) {
  if (ctx && ctx.logger && typeof ctx.logger.info === 'function') ctx.logger.info(message, extra)
}

function runnerPathFor(pluginDir) {
  return path.join(pluginDir, 'host', 'cadquery', 'runner.py')
}

function resolveBomMass(bomPath, partName, partCode) {
  if (!fs.existsSync(bomPath)) return null
  let rows = []
  const text = fs.readFileSync(bomPath, 'utf8')
  if (/\.json$/i.test(bomPath)) {
    try {
      const payload = JSON.parse(text)
      rows = Array.isArray(payload) ? payload : (payload.mechanical || payload.rows || [])
    } catch (error) {
      return null
    }
  } else {
    const lines = text.split(/\r?\n/).filter((line) => line.trim() !== '')
    if (lines.length < 2) return null
    const headers = lines[0].split(',').map((item) => item.trim().replace(/^"|"$/g, ''))
    for (const line of lines.slice(1)) {
      const cells = line.split(',').map((item) => item.trim().replace(/^"|"$/g, ''))
      const row = {}
      headers.forEach((header, index) => { row[header] = cells[index] || '' })
      rows.push(row)
    }
  }
  const textOf = (row) => JSON.stringify(row)
  const match = rows.find((row) => {
    const code = String(row['件号'] || row.code || row['代号'] || '')
    const name = String(row['名称'] || row.name || row['零件名称'] || '')
    if (partCode && code && !code.includes(partCode) && !partCode.includes(code)) return false
    if (partName && name && !name.includes(partName) && !partName.includes(name)) return false
    return Boolean(partName || partCode)
  })
  if (!match) return null
  let weight = null
  let weightKey = ''
  for (const [key, value] of Object.entries(match)) {
    if (!/质量|重量|weight|mass/i.test(key)) continue
    const number = Number(String(value).replace(/[^0-9.\-]/g, ''))
    if (!Number.isFinite(number) || number <= 0) continue
    weight = number
    weightKey = key
    break
  }
  if (weight === null) return null
  const grams = /kg|千克/i.test(weightKey) ? weight * 1000 : (weight < 10 && /单件|总重|重量/i.test(weightKey) ? weight * 1000 : weight)
  return { targetMassG: grams, row: match, key: weightKey }
}


function registerTools(ctx, config, pluginDir) {
  const logger = pluginLogger(ctx)
  const tools = ctx && ctx.tools ? ctx.tools : null
  if (tools === null) {
    logger.warn('CADQuery 插件没有可用的 tools 服务，跳过工具注册')
    return () => undefined
  }
  const runnerPath = path.join(pluginDir, 'host', 'cadquery', 'runner.py')
  const disposers = []
  disposers.push(tools.register({
    definition: CADQUERY_TOOL_DEFINITIONS[TOOL_GENERATE],
    run: (args, runCtx) => generate(args || {}, { ...(runCtx || {}), logger }, config, runnerPath),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_SET],
    run: (args, runCtx) => auditDrawingSet(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_VIEWS],
    run: (args, runCtx) => extractDrawingViews(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_PART_BUILD],
    run: async (args, runCtx) => {
      const startedAt = Date.now()
      const logger = pluginLogger(runCtx || {})
      const template = typeof args.template === 'string' ? args.template : ''
      const params = args.params && typeof args.params === 'object' ? { ...args.params } : {}
      let bomInfo = ''
      if (typeof args.bomPath === 'string' && args.bomPath.trim() !== '' && !(Number(params.targetMass) > 0)) {
        const bomPath = path.isAbsolute(args.bomPath) ? args.bomPath : path.resolve((runCtx && runCtx.workspacePath) || '.', args.bomPath)
        const resolved = resolveBomMass(bomPath, typeof args.partName === 'string' ? args.partName : '', typeof args.partCode === 'string' ? args.partCode : '')
        if (resolved) {
          params.targetMass = Math.round(resolved.targetMassG * 100) / 100
          bomInfo = 'BOM 目标质量：' + params.targetMass + ' g（' + path.basename(bomPath) + '）'
        } else {
          bomInfo = 'BOM 中未找到匹配零件，targetMass 未设置'
        }
      }
      let profileInfo = ''
      let pocketInfo = ''
      if (typeof args.profileJson === 'string' && args.profileJson.trim() !== '') {
        if (template !== 'extrude_profile' && template !== 'multi_profile') {
          return { ok: false, output: '', error: 'profileJson 支持 extrude_profile / multi_profile 模板', durationMs: Date.now() - startedAt }
        }
        const profilePath = path.isAbsolute(args.profileJson) ? args.profileJson : path.resolve((runCtx && runCtx.workspacePath) || '.', args.profileJson)
        if (!fs.existsSync(profilePath)) {
          return { ok: false, output: '', error: '轮廓 JSON 不存在：' + profilePath, durationMs: Date.now() - startedAt }
        }
        let profile = null
        try { profile = JSON.parse(fs.readFileSync(profilePath, 'utf8')) } catch (error) {
          return { ok: false, output: '', error: '轮廓 JSON 解析失败：' + String(error), durationMs: Date.now() - startedAt }
        }
        if (profile.profileClosed === false) {
          const source = String(profile.profileSource || 'unknown')
          const openEnds = Number.isFinite(Number(profile.openEnds)) ? Number(profile.openEnds) : '?'
          const suggested = Number(profile.suggestedToleranceMm) > 0 ? '（建议 toleranceMm ≥ ' + Number(profile.suggestedToleranceMm) + '）' : ''
          return { ok: false, output: '', error: '轮廓未闭合（来源 ' + source + '，开口端点 ' + openEnds + '）：拒绝用降级轮廓自动拉伸' + suggested + '。请重跑 drawing_dxf_extract 并开启 clean=true 或提高 toleranceMm，再重新生成轮廓', durationMs: Date.now() - startedAt }
        }
        const ranks = { low: 0, medium: 1, high: 2 }
        const minRank = ranks[String(args.minConfidence || 'high')] !== undefined ? ranks[String(args.minConfidence || 'high')] : 2
        const keep = (item) => ranks[String(item.confidence || 'high')] >= minRank
        const holes = (Array.isArray(profile.holes) ? profile.holes : []).filter(keep)
        const slots = (Array.isArray(profile.slots) ? profile.slots : []).filter(keep)
        const includeSlots = args.includeSlots === true
        if (template === 'extrude_profile') {
          params.profile = profile.pointsMm
          if (holes.length) params.holes = holes
          if (includeSlots && slots.length) params.slots = slots
        } else {
          if (!params.base) params.base = { profile: profile.pointsMm, thickness: numberParam(params, 'thickness', 2) }
          const subtract = Array.isArray(params.subtract) ? params.subtract.slice() : []
          const holeThickness = numberParam(params.base, 'thickness', 2) + 10
          const polygonArea = (points) => {
            if (!Array.isArray(points) || points.length < 3) return 0
            let area = 0
            for (let index = 0; index < points.length; index += 1) {
              const [x1, y1] = points[index]
              const [x2, y2] = points[(index + 1) % points.length]
              area += Number(x1) * Number(y2) - Number(x2) * Number(y1)
            }
            return Math.abs(area) / 2
          }
          const baseThickness = numberParam(params.base, 'thickness', 2)
          const density = numberParam(params, 'density', 2.7)
          const targetMass = Number(params.targetMass) || Number(args.targetMass) || 0
          let targetVolume = Number(args.targetVolume) || (targetMass > 0 ? targetMass / density * 1000 : 0)
          const pocketCandidates = (Array.isArray(profile.pockets) ? profile.pockets : [])
            .filter((item) => Array.isArray(item.pointsMm) && item.pointsMm.length >= 3)
            .sort((a, b) => Number(b.areaMm2 || 0) - Number(a.areaMm2 || 0))
            .slice(0, 12)
          let selectedPockets = pocketCandidates
          let pocketSearchInfo = ''
          if (targetVolume > 0 && pocketCandidates.length > 0 && pocketCandidates.length <= 12) {
            const baseVolume = polygonArea(profile.pointsMm) * baseThickness
            const holeVolume = holes.reduce((sum, hole) => sum + Math.PI * (Number(hole.diameter) / 2) ** 2 * baseThickness, 0)
            let best = null
            const total = 1 << pocketCandidates.length
            for (let mask = 0; mask < total; mask += 1) {
              let volume = baseVolume - holeVolume
              const chosen = []
              for (let index = 0; index < pocketCandidates.length; index += 1) {
                if (mask & (1 << index)) {
                  const pocketArea = pocketCandidates[index].areaMm2 || polygonArea(pocketCandidates[index].pointsMm)
                  volume -= pocketArea * baseThickness
                  chosen.push(pocketCandidates[index])
                }
              }
              const error = Math.abs(volume - targetVolume)
              if (best === null || error < best.error) best = { error, volume, chosen, mask }
            }
            if (best) {
              selectedPockets = best.chosen
              pocketSearchInfo = 'pocket 子集搜索：目标体积 ' + targetVolume.toFixed(1) + ' mm³，选 ' + selectedPockets.length + ' / ' + pocketCandidates.length + '，估计体积 ' + best.volume.toFixed(1) + '（误差 ' + (best.error / Math.max(1, targetVolume) * 100).toFixed(1) + '%）'
            }
          }
          pocketInfo = 'pocket ' + selectedPockets.length + ' / ' + pocketCandidates.length + (pocketSearchInfo ? '（' + pocketSearchInfo + '）' : '')
          for (const pocket of selectedPockets) {
            subtract.push({ profile: pocket.pointsMm, thickness: holeThickness, z: -1 })
          }
          for (const hole of holes) {
            const radius = Number(hole.diameter) / 2
            const circle = []
            for (let step = 0; step < 20; step += 1) {
              const angle = (Math.PI * 2 * step) / 20
              circle.push([Number(hole.x) + radius * Math.cos(angle), Number(hole.y) + radius * Math.sin(angle)])
            }
            subtract.push({ profile: circle, thickness: holeThickness, z: -1 })
          }
          if (includeSlots) {
            for (const slot of slots) {
              const halfL = Number(slot.length) / 2
              const halfW = Number(slot.width) / 2
              const radians = (Number(slot.angle) || 0) * Math.PI / 180
              const corners = [[-halfL, -halfW], [halfL, -halfW], [halfL, halfW], [-halfL, halfW]].map(([dx, dy]) => [
                Number(slot.x) + dx * Math.cos(radians) - dy * Math.sin(radians),
                Number(slot.y) + dx * Math.sin(radians) + dy * Math.cos(radians),
              ])
              subtract.push({ profile: corners, thickness: holeThickness, z: -1 })
            }
          }
          params.subtract = subtract
          params.holes = holes
          params.slots = includeSlots ? slots : []
        }
        profileInfo = '轮廓来源：' + path.basename(profilePath) + '；采纳孔 ' + holes.length + ' / ' + (profile.holes || []).length + (pocketInfo ? '，' + pocketInfo : '') + (includeSlots ? '，槽 ' + slots.length + ' / ' + (profile.slots || []).length : '，槽默认不采纳') + '（阈值 ' + String(args.minConfidence || 'high') + '）'
      }
      const script = partTemplateScript(template, params)
      if (script === '') {
        return { ok: false, output: '', error: '未知模板：' + template + '（可用 bent_plate / rect_tube / flat_plate / extrude_profile / revolve_profile / multi_profile / visual_hull）', durationMs: Date.now() - startedAt }
      }
      const expected = expectedMass(template, params)
      const name = safeName(args.name || template)
      const summary = typeof args.summary === 'string' && args.summary.trim() !== '' ? args.summary.trim() : name + '（图纸参数化模板）'
      logger.info('drawing_part_build 模板生成', { template, params })
      const result = await generate({ script, name, formats: ['step', 'stl'], summary }, { ...(runCtx || {}), logger }, config, runnerPathFor(pluginDir))
      if (!result || typeof result !== 'object') {
        return { ok: false, output: '', error: '模板执行没有返回结果', durationMs: Date.now() - startedAt }
      }
      const lines = [
        '模板：' + template + (profileInfo ? '；' + profileInfo : '') + (bomInfo ? '；' + bomInfo : '') + '；参数：' + JSON.stringify(params) + (expected === null ? '' : '；理论质量≈' + expected.toFixed(2) + ' g'),
      ]
      if (result.ok === true) {
        const output = String(result.output || '')
        const volume = /体积：\s*([\d.]+)/.exec(output)
        const bbox = /包围盒：\s*([^\n]+)/.exec(output)
        const density = numberParam(params, 'density', template === 'bent_plate' ? 2.73 : 2.68)
        if (volume) {
          const mass = Number(volume[1]) * density / 1000
          let check = '自检：体积 ' + volume[1] + ' mm³ → 质量 ' + mass.toFixed(2) + ' g'
          if (expected !== null) check += '（理论 ' + expected.toFixed(2) + ' g'
          const target = Number(params.targetMass)
          if (Number.isFinite(target) && target > 0 && expected !== null) {
            check += '；目标 ' + target.toFixed(2) + ' g，偏差 ' + ((mass - target) / target * 100).toFixed(1) + '%'
          }
          check += expected !== null ? '）' : ''
          if (bbox) check += '；包围盒 ' + bbox[1].trim()
          lines.push(check)
        }
        result.output = lines.join('\n') + '\n' + output
      } else {
        result.error = lines.join('\n') + '\n' + String(result.error || '模板执行失败')
      }
      return result
    },
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_ASSEMBLY_BUILD],
    run: async (args, runCtx) => {
      const startedAt = Date.now()
      const logger = pluginLogger(runCtx || {})
      const template = args.template === 'core_assembly' || args.template === 'total_assembly' ? args.template : ''
      const planArg = args.plan
      let plan = null
      if (planArg !== undefined && planArg !== null) {
        try {
          if (typeof planArg === 'string') {
            const planPath = path.isAbsolute(planArg) ? planArg : path.resolve((runCtx && runCtx.workspacePath) || '.', planArg)
            if (!fs.existsSync(planPath)) return { ok: false, output: '', error: '装配计划不存在：' + planPath, durationMs: Date.now() - startedAt }
            plan = JSON.parse(fs.readFileSync(planPath, 'utf8'))
          } else if (typeof planArg === 'object') {
            plan = planArg
          }
        } catch (error) {
          return { ok: false, output: '', error: '装配计划无法解析：' + String(error), durationMs: Date.now() - startedAt }
        }
      }
      if (!plan && template === '') {
        return { ok: false, output: '', error: '需要提供 plan（通用装配计划）或 template（内置示例）之一', durationMs: Date.now() - startedAt }
      }
      const params = args.params && typeof args.params === 'object' ? args.params : {}
      let script = ''
      if (plan) {
        try {
          script = buildAssemblyPlanScript(plan, (runCtx && runCtx.workspacePath) || '')
        } catch (error) {
          return { ok: false, output: '', error: '装配计划无效：' + String(error), durationMs: Date.now() - startedAt }
        }
      } else {
        script = template === 'total_assembly' ? buildTotalAssemblyScript(params) : buildCoreAssemblyScript(params)
      }
      const name = safeName(args.name || 'core-assembly')
      const result = await generate({ script, name, formats: ['step', 'stl'], summary: name + ' 芯体组件装配（阶段 D 原型）' }, { ...(runCtx || {}), logger }, config, runnerPathFor(pluginDir))
      if (result && result.ok === true) {
        const bbox = /包围盒：([^\n]+)/.exec(String(result.output || ''))
        let reportLine = ''
        try {
          const reportPath = path.join((runCtx && runCtx.workspacePath) || '', 'assembly-report.json')
          if (fs.existsSync(reportPath)) {
            const report = JSON.parse(fs.readFileSync(reportPath, 'utf8'))
            reportLine = 'AABB 干涉对：' + report.aabbOverlaps + '（快速筛查）' + (report.samplePairs && report.samplePairs.length ? '；示例：' + report.samplePairs.join('、') : '') + '\n'
            if (typeof report.booleanIntersections === 'number') {
              reportLine += '布尔干涉：' + report.booleanIntersections + ' 对（已检查 ' + report.checkedPairs + ' 对）；异常干涉：' + report.unexpectedIntersections + ' 对'
              if (report.unexpectedSamples && report.unexpectedSamples.length) {
                reportLine += '；示例：' + report.unexpectedSamples.map((item) => item.a + '/' + item.b + ' ' + item.volume + 'mm³').join('、')
              }
              reportLine += '\n'
            }
            if (report.matesResidual && report.matesResidual.length) {
              reportLine += '约束残差：' + report.matesResidual.map((item) => item.a + '/' + item.b + ' ' + item.residual).join('、') + '\n'
            }
            if (report.matesApplied && report.matesApplied.length) {
              reportLine += '装配约束：' + report.matesApplied.map((item) => item.a + '→' + item.b + ' ' + item.axis + ' ' + item.type + ' Δ' + (item.deltaDeg !== undefined ? item.deltaDeg + '°' : (Array.isArray(item.delta) ? item.delta.join('/') + 'mm' : item.delta + 'mm'))).join('；') + '\n'
            }
            if (typeof report.clearancePairs === 'number') {
              reportLine += '间隙检查（≤ ' + (plan && plan.clearanceThreshold ? plan.clearanceThreshold : 0.5) + ' mm）：' + report.clearancePairs + ' 对'
              if (report.clearanceSamples && report.clearanceSamples.length) {
                reportLine += '；示例：' + report.clearanceSamples.map((item) => item.a + '/' + item.b + ' ' + item.gap + 'mm').join('、')
              }
              reportLine += '\n'
            }
            fs.unlinkSync(reportPath)
          }
        } catch (error) {
          reportLine = ''
        }
        result.output = '装配来源：' + (plan ? '通用装配计划' : '内置模板 ' + template) + (plan ? '（' + (plan.name || 'unnamed') + '）' : '；参数：' + JSON.stringify(params)) + '\n' + (bbox ? '整体包围盒：' + bbox[1] + '\n' : '') + reportLine + String(result.output || '')
      }
      return result
    },
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_SHEET_CENSUS],
    run: (args, runCtx) => runSheetCensus(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_COMPARE],
    run: (args, runCtx) => compareDrawingProjection(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_PART_PLAN],
    run: (args, runCtx) => inferPartPlan(args || {}, { ...(runCtx || {}) }, config),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DRAWING_RECONST],
    run: (args, runCtx) => drawingReconstruct(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DXF_EXTRACT],
    run: (args, runCtx) => extractDxfDrawings(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DXF_AUDIT],
    run: (args, runCtx) => auditDxfDrawings(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: STEP_TOOL_DEFINITIONS[TOOL_STEP_INSPECT],
    run: (args, runCtx) => inspectStepPart(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: STEP_TOOL_DEFINITIONS[TOOL_STEP_HEAL],
    run: (args, runCtx) => healStepFile(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: STEP_TOOL_DEFINITIONS[TOOL_DXF_CLEAN],
    run: (args, runCtx) => cleanDxfFile(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_PROFILE_EXTRACT],
    run: (args, runCtx) => extractDrawingProfile(args || {}, { ...(runCtx || {}), logger }, config, pluginDir),
  }))
  disposers.push(tools.register({
    definition: DRAWING_TOOL_DEFINITIONS[TOOL_DELIVER],
    run: (args, runCtx) => deliverDrawingOutput(args || {}, { ...(runCtx || {}) }),
  }))
  disposers.push(tools.register({
    definition: CADQUERY_TOOL_DEFINITIONS[TOOL_LOCAL],
    run: (args, runCtx) => {
      try {
        const script = buildLocalScript(String(args.kind || ''), args.params || {})
        return generate({ ...args, script }, runCtx, config, runnerPath)
      } catch (error) {
        return { ok: false, output: '', error: String(error && error.message || error), durationMs: 0 }
      }
    },
  }))
  disposers.push(tools.register({
    definition: CADQUERY_TOOL_DEFINITIONS[TOOL_REFERENCE],
    run: () => ({ ok: true, output: REFERENCE, durationMs: 0 }),
  }))
  logger.info('CADQuery 工具已注册', { tools: [TOOL_GENERATE, TOOL_DRAWING_SET, TOOL_DRAWING_VIEWS, TOOL_DXF_EXTRACT, TOOL_DXF_AUDIT, TOOL_DRAWING_RECONST, TOOL_STEP_INSPECT, TOOL_STEP_HEAL, TOOL_DXF_CLEAN, TOOL_PROFILE_EXTRACT, TOOL_PART_PLAN, TOOL_PART_BUILD, TOOL_ASSEMBLY_BUILD, TOOL_SHEET_CENSUS, TOOL_DRAWING_COMPARE, TOOL_DELIVER, TOOL_LOCAL, TOOL_REFERENCE] })
  return () => {
    for (const dispose of disposers) {
      try { if (typeof dispose === 'function') dispose() } catch {}
    }
  }
}

export function apply(ctx, config) {
  const settings = config && typeof config === 'object' ? config : {}
  const logger = pluginLogger(ctx)
  const pluginDir = ctx && typeof ctx.dir === 'string' ? ctx.dir : ''
  logger.info('CADQuery 插件已激活', { pythonCandidates: PYTHON_CANDIDATES.length, pluginDir })
  const disposeTools = registerTools(ctx, settings, pluginDir)
  // 后台预热解释器缓存；失败由工具层报告。
  void Promise.resolve().then(() => {
    const python = resolvePython(settings, logger)
    if (python !== null) logger.info('CADQuery 环境检查通过', { python })
  }).catch(() => undefined)
  return () => {
    try { disposeTools() } catch {}
  }
}

export default { apply }
