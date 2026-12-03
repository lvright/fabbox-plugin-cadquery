#!/usr/bin/env node
/* 在插件发布工作流里生成 market-entry.json，供 fabbox-market 聚合。
 *
 * 用法：
 *   node scripts/build-market-entry.mjs \
 *     --plugin plugin.json --asset plugin-1.2.0.tgz --sha256 <hex> \
 *     --url https://github.com/OWNER/REPO/releases/download/v1.2.0/plugin-1.2.0.tgz \
 *     --out market-entry.json
 */
import fs from 'node:fs'
import path from 'node:path'

function arg(name, fallback = '') {
  const index = process.argv.indexOf('--' + name)
  if (index === -1) return fallback
  const value = process.argv[index + 1]
  return value && !value.startsWith('--') ? value : fallback
}

function fail(message) {
  console.error('build-market-entry: ' + message)
  process.exit(1)
}

const pluginFile = path.resolve(arg('plugin', 'plugin.json'))
const outFile = path.resolve(arg('out', 'market-entry.json'))
const asset = arg('asset')
const sha256 = arg('sha256').toLowerCase()
const url = arg('url')

if (!fs.existsSync(pluginFile)) fail('plugin.json 不存在：' + pluginFile)
if (!asset) fail('缺少 --asset')
if (!/^[0-9a-f]{64}$/.test(sha256)) fail('--sha256 必须是 64 位十六进制')
if (!/^https:\/\//.test(url)) fail('--url 必须是 https')

let plugin
try {
  plugin = JSON.parse(fs.readFileSync(pluginFile, 'utf8'))
} catch (error) {
  fail('无法解析 plugin.json：' + String(error instanceof Error ? error.message : error))
}
const pkgFile = path.join(path.dirname(pluginFile), 'package.json')
let pkg = {}
if (fs.existsSync(pkgFile)) {
  try {
    pkg = JSON.parse(fs.readFileSync(pkgFile, 'utf8'))
  } catch {
    pkg = {}
  }
}
const id = typeof plugin.id === 'string' ? plugin.id.trim() : ''
const version = typeof plugin.version === 'string' ? plugin.version.trim() : ''
if (!/^[A-Za-z0-9._-]{1,64}$/.test(id)) fail('plugin.json 的 id 无效')
if (!version) fail('plugin.json 缺少 version')
const market = plugin.market && typeof plugin.market === 'object' ? plugin.market : {}
const categories = Array.isArray(market.categories)
  ? market.categories.map((item) => String(item)).filter(Boolean).slice(0, 8)
  : (typeof plugin.category === 'string' && plugin.category.trim() ? [plugin.category.trim()] : [])
const entry = {
  schema: 'fabbox-market-entry/v1',
  id,
  name: typeof pkg.name === 'string' && pkg.name ? pkg.name : id,
  displayName: typeof plugin.name === 'string' && plugin.name ? plugin.name : (typeof plugin.displayName === 'string' && plugin.displayName ? plugin.displayName : id),
  description: typeof plugin.description === 'string' ? plugin.description : (typeof pkg.description === 'string' ? pkg.description : ''),
  version,
  ...(typeof plugin.author === 'string' && plugin.author ? { author: plugin.author } : (typeof pkg.author === 'string' && pkg.author ? { author: pkg.author } : {})),
  ...(typeof plugin.homepage === 'string' && plugin.homepage ? { homepage: plugin.homepage } : (typeof pkg.homepage === 'string' && pkg.homepage ? { homepage: pkg.homepage } : {})),
  ...(typeof plugin.icon === 'string' && plugin.icon ? { icon: plugin.icon } : {}),
  ...(typeof plugin.accent === 'string' && plugin.accent ? { accent: plugin.accent } : {}),
  categories,
  ...(typeof market.minHostVersion === 'string' && market.minHostVersion ? { minHostVersion: market.minHostVersion } : {}),
  publishedAt: new Date().toISOString(),
  source: { type: 'tarball', url, sha256 },
}
fs.mkdirSync(path.dirname(outFile), { recursive: true })
fs.writeFileSync(outFile, JSON.stringify(entry, null, 2) + '\n', 'utf8')
console.log('build-market-entry: ' + id + '@' + version + ' → ' + path.relative(process.cwd(), outFile))
console.log('  asset: ' + asset)
