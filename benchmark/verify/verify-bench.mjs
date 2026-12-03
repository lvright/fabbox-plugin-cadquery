#!/usr/bin/env node
/* 与产品无关的 CAD 基准 / 回归记分卡。
 *
 * 用例在 plugins/fabbox/fabbox-cadquery/benchmark/cases.json 里：
 *   - kind=suite：跑已有的 verify 脚本或 Python CLI，记录是否通过；
 *   - kind=dataset：导入开源数据集子集，比对其 manifest 里声明的几何指标。子集是
 *     仅供开发用的 fixture（plugins/fabbox/fabbox-cadquery/benchmark/datasets 已 gitignore），因此子集缺失
 *     记为 SKIP 而不是失败；``item.runner`` 指定适配脚本（默认
 *     plugins/fabbox/fabbox-cadquery/benchmark/dataset_metrics.py），其输出里的 ``skipped:true`` 同样记为
 *     SKIP（数据未下载）。
 *
 * 用法：
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-bench.mjs                     # 与基线比对
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-bench.mjs --update-baseline   # 重写基线
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-bench.mjs --category=text2cad
 *   node plugins/fabbox/fabbox-cadquery/benchmark/verify/verify-bench.mjs --case=text-mounting-plate
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'

const ROOT = path.resolve(import.meta.dirname, '..', '..', '..', '..', '..')
const PLUGIN = path.join(ROOT, 'plugins/fabbox/fabbox-cadquery')
const CASES_PATH = path.join(PLUGIN, 'benchmark/cases.json')
const BASELINE_PATH = path.join(PLUGIN, 'benchmark/baseline.json')
const OUT_DIR = path.join(ROOT, 'build/bench')
const OUT_PATH = path.join(OUT_DIR, 'latest.json')

const argv = process.argv.slice(2)
const flag = (name) => {
  const hit = argv.find((item) => item === '--' + name || item.startsWith('--' + name + '='))
  if (!hit) return undefined
  if (hit.includes('=')) return hit.slice(hit.indexOf('=') + 1)
  return true
}
const UPDATE_BASELINE = argv.includes('--update-baseline')
const CATEGORY = typeof flag('category') === 'string' ? flag('category') : ''
const ONLY_CASE = typeof flag('case') === 'string' ? flag('case') : ''
const JSON_ONLY = argv.includes('--json')

if (!fs.existsSync(CASES_PATH)) {
  console.error('缺少 benchmark/cases.json：' + CASES_PATH)
  process.exit(2)
}
const casesDoc = JSON.parse(fs.readFileSync(CASES_PATH, 'utf8'))
const defaults = casesDoc.defaults || {}
const cases = (casesDoc.cases || []).filter((item) => {
  if (CATEGORY && item.category !== CATEGORY) return false
  if (ONLY_CASE && item.id !== ONLY_CASE) return false
  return true
})
if (cases.length === 0) {
  console.error('没有匹配的用例（category=' + (CATEGORY || '-') + ', case=' + (ONLY_CASE || '-') + '）')
  process.exit(2)
}

let baseline = {}
if (fs.existsSync(BASELINE_PATH) && !UPDATE_BASELINE) {
  try { baseline = JSON.parse(fs.readFileSync(BASELINE_PATH, 'utf8')) } catch { baseline = {} }
}

const round = (value) => (Number.isFinite(value) ? Math.round(value * 1000) / 1000 : value)
const sizeText = (bbox) => (Array.isArray(bbox) ? bbox.map((value) => String(round(value))).join('×') : '-')

function runSuiteCase(item) {
  const startedAt = Date.now()
  const command = String(item.command || '')
  const args = Array.isArray(item.args) ? item.args.map(String) : []
  if (!command) return { status: 'BLOCKED', note: 'suite 缺少 command', durationMs: noDuration(startedAt) }
  const running = spawnSync(command, args, {
    cwd: ROOT,
    encoding: 'utf8',
    timeout: Number(item.timeoutMs || defaults.timeoutMs || 180000),
    env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
  })
  const stdout = String(running.stdout || '')
  const stderr = String(running.stderr || '')
  if (running.error) {
    return { status: 'BLOCKED', note: String(running.error.message || running.error), durationMs: Date.now() - startedAt }
  }
  const expect = typeof item.expect === 'string' && item.expect !== '' ? item.expect : ''
  const pass = running.status === 0 && (expect === '' || (stdout + stderr).includes(expect))
  return {
    status: pass ? 'PASS' : 'FAIL',
    metrics: { ok: pass, exitCode: running.status },
    note: pass ? '' : (stderr.trim() || stdout.trim()).slice(-220),
    durationMs: Date.now() - startedAt,
  }
}

function noDuration(startedAt) {
  return Date.now() - startedAt
}

function runDatasetCase(item) {
  const startedAt = Date.now()
  const manifestPath = path.resolve(ROOT, String(item.manifest || ''))
  if (!fs.existsSync(manifestPath)) {
    return {
      status: 'SKIP',
      note: '数据集未下载（本地开发可选）：' + String(item.manifest || ''),
      durationMs: noDuration(startedAt),
    }
  }
  const scriptPath = path.resolve(ROOT, String(item.runner || 'plugins/fabbox/fabbox-cadquery/benchmark/dataset_metrics.py'))
  if (!fs.existsSync(scriptPath)) return { status: 'BLOCKED', note: '缺少数据集适配器：' + path.relative(ROOT, scriptPath), durationMs: noDuration(startedAt) }
  const python = process.env.FABBOX_CADQUERY_PYTHON || (fs.existsSync('/opt/anaconda3/bin/python3') ? '/opt/anaconda3/bin/python3' : 'python3')
  const running = spawnSync(python, [scriptPath, manifestPath], {
    cwd: ROOT,
    encoding: 'utf8',
    timeout: Number(item.timeoutMs || defaults.timeoutMs || 180000),
    maxBuffer: 128 * 1024 * 1024,
    env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
  })
  const stdout = String(running.stdout || '')
  const stderr = String(running.stderr || '')
  if (running.error) return { status: 'BLOCKED', note: String(running.error.message || running.error), durationMs: noDuration(startedAt) }
  const line = stdout.split(/\r?\n/).reverse().find((entry) => entry.startsWith('FABBOX_DATASET_RESULT '))
  let payload = null
  try { payload = line ? JSON.parse(line.slice('FABBOX_DATASET_RESULT '.length)) : null } catch { payload = null }
  if (!payload) {
    return { status: 'FAIL', note: (stderr.trim() || stdout.trim()).slice(-220), durationMs: Date.now() - startedAt }
  }
  if (payload.skipped === true) {
    return { status: 'SKIP', note: String(payload.reason || '数据集未下载'), durationMs: Date.now() - startedAt }
  }
  const pass = running.status === 0 && payload.ok === true
  const failures = Array.isArray(payload.failures) ? payload.failures : []
  return {
    status: pass ? 'PASS' : 'FAIL',
    metrics: {
      ok: pass,
      models: Number(payload.models) || 0,
      featureClasses: Array.isArray(payload.featureClasses) ? payload.featureClasses.length : 0,
      failures: failures.length,
    },
    note: pass ? '' : failures.slice(0, 2)
      .map((entry) => entry.id + ': ' + (entry.issues || []).join('；')).join(' | ').slice(0, 220),
    durationMs: Date.now() - startedAt,
  }
}

function compare(item, actual) {
  if (!actual.metrics || actual.status === 'BLOCKED') return actual
  const base = (baseline && baseline.cases ? baseline.cases[item.id] : baseline[item.id])
  const tol = Number(item.bboxToleranceMm || defaults.bboxToleranceMm || 0.1)
  const volumeTol = Number(item.volumeTolerancePct || defaults.volumeTolerancePct || 1.0) / 100
  const issues = []
  if (!base) return { ...actual, status: 'NEW' }
  if (base.ok === false && actual.metrics.ok === false) {
    return { ...actual, status: 'KNOWN_FAIL', note: actual.note || 'baseline 中已记录失败' }
  }
  if (base.ok !== actual.metrics.ok) issues.push('ok ' + base.ok + ' → ' + actual.metrics.ok)
  if (base.ok && actual.metrics.ok) {
    if (Array.isArray(base.bbox) && Array.isArray(actual.metrics.actualBbox)) {
      for (let i = 0; i < 3; i += 1) {
        const delta = Math.abs(Number(base.bbox[i]) - Number(actual.metrics.actualBbox[i]))
        if (Number.isFinite(delta) && delta > tol) issues.push('bbox[' + i + '] Δ' + round(delta) + 'mm')
      }
    }
    if (base.holes !== undefined && actual.metrics.holes !== undefined && base.holes !== actual.metrics.holes) {
      issues.push('holes ' + base.holes + ' → ' + actual.metrics.holes)
    }
    if (base.bodies !== undefined && actual.metrics.bodies !== undefined && base.bodies !== actual.metrics.bodies) {
      issues.push('bodies ' + base.bodies + ' → ' + actual.metrics.bodies)
    }
    if (base.models !== undefined && actual.metrics.models !== undefined && base.models !== actual.metrics.models) {
      issues.push('models ' + base.models + ' → ' + actual.metrics.models)
    }
    if (base.featureClasses !== undefined && actual.metrics.featureClasses !== undefined
      && base.featureClasses !== actual.metrics.featureClasses) {
      issues.push('featureClasses ' + base.featureClasses + ' → ' + actual.metrics.featureClasses)
    }
    if (Number(base.volume) > 0 && Number(actual.metrics.volume) > 0) {
      const delta = Math.abs(Number(base.volume) - Number(actual.metrics.volume)) / Number(base.volume)
      if (delta > volumeTol) issues.push('volume Δ' + round(delta * 100) + '%')
    }
  }
  if (issues.length > 0) return { ...actual, status: 'FAIL', note: issues.join('；') }
  return { ...actual, status: actual.status === 'PASS' ? 'PASS' : actual.status }
}

const results = []
for (const item of cases) {
  let actual
  try {
    actual = item.kind === 'suite' ? runSuiteCase(item) : runDatasetCase(item)
  } catch (error) {
    actual = { status: 'FAIL', note: String(error && error.stack || error).slice(0, 300), durationMs: 0 }
  }
  actual = compare(item, actual)
  results.push({ id: item.id, category: item.category, kind: item.kind, ...actual })
  if (!JSON_ONLY) {
    const row = [
      String(item.category || '').padEnd(10),
      String(item.id).padEnd(30),
      String(actual.status).padEnd(10),
      String(actual.metrics && actual.metrics.actualBbox ? sizeText(actual.metrics.actualBbox) : '-').padEnd(18),
      String(actual.metrics && actual.metrics.holes !== undefined ? actual.metrics.holes : '-').padEnd(6),
      String(actual.durationMs || 0).padStart(6) + 'ms',
      actual.note || '',
    ]
    console.log(row.join('  '))
  }
}

const summary = results.reduce((acc, item) => {
  acc[item.status] = (acc[item.status] || 0) + 1
  return acc
}, {})

if (UPDATE_BASELINE) {
  const payload = { schema: 'fabbox-bench-baseline/v1', updatedAt: new Date().toISOString(), cases: {} }
  if (fs.existsSync(BASELINE_PATH)) {
    try {
      const old = JSON.parse(fs.readFileSync(BASELINE_PATH, 'utf8'))
      payload.cases = old.cases || {}
    } catch { payload.cases = {} }
  }
  for (const item of results) {
    if (item.status === 'BLOCKED' || !item.metrics) continue
    payload.cases[item.id] = {
      ok: Boolean(item.metrics.ok),
      bbox: item.metrics.actualBbox || null,
      volume: item.metrics.volume,
      holes: item.metrics.holes,
      bodies: item.metrics.bodies,
      commands: item.metrics.commands,
      mates: item.metrics.mates,
      models: item.metrics.models,
      featureClasses: item.metrics.featureClasses,
    }
  }
  fs.mkdirSync(path.dirname(BASELINE_PATH), { recursive: true })
  fs.writeFileSync(BASELINE_PATH, JSON.stringify(payload, null, 2) + '\n', 'utf8')
}

fs.mkdirSync(OUT_DIR, { recursive: true })
fs.writeFileSync(OUT_PATH, JSON.stringify({
  schema: 'fabbox-bench-result/v1',
  generatedAt: new Date().toISOString(),
  baselineUpdated: UPDATE_BASELINE,
  summary,
  results,
}, null, 2) + '\n', 'utf8')

console.log('')
console.log('SUMMARY ' + Object.entries(summary).map(([key, value]) => key + '=' + value).join(' ') + ' · ' + OUT_PATH)
if (UPDATE_BASELINE) console.log('baseline 已更新：' + BASELINE_PATH)
process.exitCode = (summary.FAIL || 0) > 0 ? 1 : 0
