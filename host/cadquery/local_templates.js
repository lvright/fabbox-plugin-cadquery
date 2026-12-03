/** 确定性的本地 CAD 模板，全程不调用 LLM。 */
function num(value, fallback) {
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : fallback
}

function holeCuts(cq, holes, thickness) {
  const lines = []
  for (const hole of Array.isArray(holes) ? holes : []) {
    const x = num(hole.x, 0)
    const y = num(hole.y, 0)
    const diameter = num(hole.diameter || hole.d, 5)
    const depth = num(hole.depth, thickness + 2)
    lines.push('hole = cq.Workplane("XY").workplane(offset=' + (-1) + ').center(' + x + ', ' + y + ').circle(' + (diameter / 2) + ').extrude(' + depth + ')')
    lines.push('result = result.cut(hole)')
  }
  return lines
}

function buildLocalScript(kind, params) {
  const p = params || {}
  const lines = []
  if (kind === 'plate') {
    const length = num(p.length, 120)
    const width = num(p.width, 80)
    const thickness = num(p.thickness, 10)
    lines.push('result = cq.Workplane("XY").box(' + length + ', ' + width + ', ' + thickness + ')')
    lines.push(...holeCuts('cq', p.holes, thickness))
    if (num(p.fillet, 0) > 0) lines.push('result = result.edges("|Z").fillet(' + num(p.fillet, 0) + ')')
  } else if (kind === 'bracket') {
    const length = num(p.length, 80)
    const width = num(p.width, 50)
    const height = num(p.height, 50)
    const thickness = num(p.thickness, 6)
    lines.push('base = cq.Workplane("XY").box(' + length + ', ' + width + ', ' + thickness + ')')
    lines.push('wall = cq.Workplane("XY").box(' + length + ', ' + thickness + ', ' + height + ').translate((0, ' + (width / 2 - thickness / 2) + ', ' + (height / 2) + '))')
    lines.push('result = base.union(wall)')
    lines.push(...holeCuts('cq', p.holes, thickness))
  } else if (kind === 'flange') {
    const outer = num(p.outerDiameter, 100)
    const bore = num(p.bore, 30)
    const thickness = num(p.thickness, 12)
    lines.push('result = cq.Workplane("XY").circle(' + (outer / 2) + ').extrude(' + thickness + ')')
    lines.push('result = result.cut(cq.Workplane("XY").circle(' + (bore / 2) + ').extrude(' + (thickness + 2) + '))')
    const boltCircle = num(p.boltCircle, outer * 0.75)
    const boltDiameter = num(p.boltDiameter, 10)
    const count = Math.max(1, Math.round(num(p.boltCount, 6)))
    for (let index = 0; index < count; index += 1) {
      const angle = Math.PI * 2 * index / count
      const x = Math.cos(angle) * boltCircle / 2
      const y = Math.sin(angle) * boltCircle / 2
      lines.push('result = result.cut(cq.Workplane("XY").center(' + x + ', ' + y + ').circle(' + (boltDiameter / 2) + ').extrude(' + (thickness + 2) + '))')
    }
  } else if (kind === 'shaft') {
    const segments = Array.isArray(p.segments) && p.segments.length ? p.segments : [{ diameter: 20, length: 60 }]
    let offset = 0
    segments.forEach((segment, index) => {
      const diameter = num(segment.diameter, 20)
      const length = num(segment.length, 40)
      const line = 'cq.Workplane("XY").workplane(offset=' + offset + ').circle(' + (diameter / 2) + ').extrude(' + length + ')'
      lines.push(index === 0 ? 'result = ' + line : 'result = result.union(' + line + ')')
      offset += length
    })
  } else if (kind === 'hinge') {
    const leafLength = num(p.leafLength, 80)
    const leafWidth = num(p.leafWidth, 50)
    const thickness = num(p.thickness, 4)
    const gap = num(p.gap, 2)
    const pin = num(p.pinDiameter, 8)
    lines.push('leafA = cq.Workplane("XY").box(' + leafLength + ', ' + leafWidth + ', ' + thickness + ').translate((0, ' + (-(leafWidth / 2 + gap / 2)) + ', 0))')
    lines.push('leafB = cq.Workplane("XY").box(' + leafLength + ', ' + leafWidth + ', ' + thickness + ').translate((0, ' + (leafWidth / 2 + gap / 2) + ', 0))')
    lines.push('pin = cq.Workplane("YZ").circle(' + (pin / 2) + ').extrude(' + leafLength + ').translate((-' + (leafLength / 2) + ', 0, ' + (thickness / 2) + '))')
    lines.push('result = leafA.union(leafB).union(pin)')
  } else {
    throw new Error('unsupported local CAD template: ' + kind)
  }
  lines.push('result = result')
  return lines.join('\n')
}

export { buildLocalScript }
