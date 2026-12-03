/**
 * CADQuery 脚本模板：参数化零件与本地模板的 Python 生成
 */
function numberParam(params, key, fallback) {
  const value = Number(params && params[key])
  return Number.isFinite(value) && value > 0 ? value : fallback
}

function buildBentPlateScript(params) {
  const width = numberParam(params, 'width', 30)
  const height = numberParam(params, 'height', 40.8)
  const thickness = numberParam(params, 'thickness', 2)
  const flange = numberParam(params, 'flange', 6)
  const fillet = numberParam(params, 'fillet', 5)
  const density = numberParam(params, 'density', 2.73)
  return [
    'import cadquery as cq',
    '',
    '# bent sheet plate: vertical leg + top flange, two bottom corner fillets',
    'width = ' + width,
    'height = ' + height,
    'thickness = ' + thickness,
    'flange = ' + flange,
    'fillet_r = ' + fillet,
    'density = ' + density,
    'profile = (',
    '    cq.Workplane("XZ")',
    '    .moveTo(0, 0).lineTo(0, height).lineTo(flange, height)',
    '    .lineTo(flange, height - thickness).lineTo(thickness, height - thickness)',
    '    .lineTo(thickness, 0).close()',
    ')',
    'result = profile.extrude(width)',
    'try:',
    '    result = result.edges("|X and <Z").fillet(fillet_r)',
    'except Exception:',
    '    pass  # keep the plate valid if the fillet cannot be applied',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'assert abs(_bb.xlen - flange) < 0.8, "bbox.xlen %.2f" % _bb.xlen',
    'assert abs(_bb.ylen - width) < 0.8, "bbox.ylen %.2f" % _bb.ylen',
    'assert abs(_bb.zlen - height) < 0.8, "bbox.zlen %.2f" % _bb.zlen',
    'result = result',
    'print("PART_CHECK", _bb.xlen, _bb.ylen, _bb.zlen, round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function buildRectTubeScript(params) {
  const width = numberParam(params, 'width', 20.5)
  const height = numberParam(params, 'height', 18.55)
  const length = numberParam(params, 'length', 238)
  const wall = numberParam(params, 'wall', 1.15)
  const density = numberParam(params, 'density', 2.68)
  const slots = params && typeof params.slots === 'object' && params.slots !== null ? params.slots : null
  const holes = params && typeof params.holes === 'object' && params.holes !== null ? params.holes : null
  const slotCount = slots ? Math.max(0, Math.round(numberParam(slots, 'count', 36))) : 0
  const slotPitch = slots ? numberParam(slots, 'pitch', 6.2) : 6.2
  const slotLength = slots ? numberParam(slots, 'length', 12) : 12
  const slotWidth = slots ? numberParam(slots, 'width', 3.2) : 3.2
  const slotStart = slots && Number.isFinite(Number(slots.start)) ? Number(slots.start) : -((slotCount - 1) * slotPitch) / 2
  const holeCount = holes ? Math.max(0, Math.round(numberParam(holes, 'count', 16))) : 0
  const holePitch = holes ? numberParam(holes, 'pitch', 11.7) : 11.7
  const holeDiameter = holes ? numberParam(holes, 'diameter', 3.0) : 3.0
  const holeStart = holes && Number.isFinite(Number(holes.start)) ? Number(holes.start) : -((holeCount - 1) * holePitch) / 2
  return [
    'import cadquery as cq',
    '',
    '# rectangular header tube with insertion slots / holes (drawing-driven)',
    'width = ' + width,
    'height = ' + height,
    'length = ' + length,
    'wall = ' + wall,
    'density = ' + density,
    'outer = cq.Workplane("XY").rect(width, height).extrude(length)',
    'inner = cq.Workplane("XY").rect(width - 2 * wall, height - 2 * wall).extrude(length)',
    'result = outer.cut(inner).translate((0, 0, -length / 2))',
    'slot_count = ' + slotCount,
    'slot_pitch = ' + slotPitch,
    'slot_len = ' + slotLength,
    'slot_w = ' + slotWidth,
    'slot_start = ' + slotStart,
    'hole_count = ' + holeCount,
    'hole_pitch = ' + holePitch,
    'hole_d = ' + holeDiameter,
    'hole_start = ' + holeStart,
    'for i in range(slot_count):',
    '    z = slot_start + i * slot_pitch',
    '    cutter = cq.Workplane("XY").box(slot_len, wall + 0.4, slot_w).translate((0, height / 2 - wall / 2 + 0.2, z))',
    '    result = result.cut(cutter)',
    'for i in range(hole_count):',
    '    z = hole_start + i * hole_pitch',
    '    cutter = cq.Workplane("XZ", origin=(0, height / 2 + 0.2, 0)).center(0, z).circle(hole_d / 2).extrude(wall + 0.4)',
    '    result = result.cut(cutter)',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'assert abs(_bb.xlen - width) < 0.8, "bbox.xlen %.2f" % _bb.xlen',
    'assert abs(_bb.ylen - height) < 0.8, "bbox.ylen %.2f" % _bb.ylen',
    'assert abs(_bb.zlen - length) < 1.5, "bbox.zlen %.2f" % _bb.zlen',
    'print("PART_CHECK", _bb.xlen, _bb.ylen, _bb.zlen, round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function buildExtrudeProfileScript(params) {
  const points = Array.isArray(params && params.profile) ? params.profile : []
  if (points.length < 3) return ''
  const thickness = numberParam(params, 'thickness', 2)
  const plane = typeof params.plane === 'string' && ['XY', 'XZ', 'YZ'].includes(params.plane) ? params.plane : 'XY'
  const density = numberParam(params, 'density', 2.7)
  const holes = Array.isArray(params && params.holes) ? params.holes : []
  const slots = Array.isArray(params && params.slots) ? params.slots : []
  return [
    'import cadquery as cq',
    '',
    '# generic profile extrusion (closed polyline in a workplane)',
    'profile = ' + JSON.stringify(points),
    'thickness = ' + thickness,
    'density = ' + density,
    'plane = "' + plane + '"',
    'wp = cq.Workplane("' + plane + '").polyline([(float(x), float(y)) for x, y in profile]).close()',
    'result = wp.extrude(thickness)',
    'holes = ' + JSON.stringify(holes),
    'slots = ' + JSON.stringify(slots),
    'if plane == "XY":',
    '    for hole in holes:',
    '        result = result.faces(">Z").workplane().pushPoints([(float(hole["x"]), float(hole["y"]))]).hole(float(hole.get("diameter", 3)))',
    '    for slot in slots:',
    '        cutter = cq.Workplane("XY").center(float(slot["x"]), float(slot["y"])).slot2D(float(slot.get("length", 10)), float(slot.get("width", 2)), float(slot.get("angle", 0))).extrude(thickness + 2).translate((0, 0, -1))',
    '        result = result.cut(cutter)',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'assert _vol > 0 and len(result.val().Solids()) >= 1, "profile 未生成有效实体"',
    'print("PROFILE_CHECK", round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2), round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function buildVisualHullScript(params) {
  const views = Array.isArray(params && params.views) ? params.views : []
  if (views.length < 2) return ''
  const density = numberParam(params, 'density', 2.7)
  const subtractions = (Array.isArray(params && params.subtractions) ? params.subtractions : []).map((item) => ({
    axis: String(item.axis || 'Z').toUpperCase(),
    profile: Array.isArray(item.profile) ? item.profile : [],
    depth: numberParam(item, 'depth', 100),
  })).filter((item) => item.profile.length >= 3)
  const viewData = views.map((item) => ({
    axis: String(item.axis || 'Z').toUpperCase(),
    profile: Array.isArray(item.profile) ? item.profile : [],
    depth: numberParam(item, 'depth', 100),
  })).filter((item) => item.profile.length >= 3)
  if (viewData.length < 2) return ''
  return [
    'import cadquery as cq',
    '',
    '# visual hull: intersect centered extrusions from multiple orthographic views',
    'views = ' + JSON.stringify(viewData),
    'subtractions = ' + JSON.stringify(subtractions),
    'density = ' + density,
    'def centered(shape):',
    '    bb = shape.val().BoundingBox()',
    '    return shape.translate((-(bb.xmin + bb.xmax) / 2, -(bb.ymin + bb.ymax) / 2, -(bb.zmin + bb.zmax) / 2))',
    'def hull(pts):',
    '    pts = sorted(set((round(float(x), 4), round(float(y), 4)) for x, y in pts))',
    '    if len(pts) <= 2:',
    '        return pts',
    '    def cross(o, a, b):',
    '        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])',
    '    lower = []',
    '    for point in pts:',
    '        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:',
    '            lower.pop()',
    '        lower.append(point)',
    '    upper = []',
    '    for point in reversed(pts):',
    '        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:',
    '            upper.pop()',
    '        upper.append(point)',
    '    return lower[:-1] + upper[:-1]',
    'view_centers = {}',
    'for item in views:',
    '    xs = [float(p[0]) for p in item["profile"]]',
    '    ys = [float(p[1]) for p in item["profile"]]',
    '    view_centers[item["axis"]] = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)',
    'def make_view(item):',
    '    plane = {"Z": "XY", "Y": "XZ", "X": "YZ"}.get(item["axis"], "XY")',
    '    points = [(float(x), float(y)) for x, y in item["profile"]]',
    '    for attempt in (points, hull(points)):',
    '        try:',
    '            wp = cq.Workplane(plane).polyline(attempt).close().extrude(item["depth"])',
    '            if wp.val().Volume() > 0:',
    '                return centered(wp)',
    '        except Exception:',
    '            continue',
    '    raise RuntimeError("无法从轮廓生成实体")',
    'solids = [make_view(item) for item in views]',
    'result = solids[0]',
    'for solid in solids[1:]:',
    '    result = result.intersect(solid)',
    'for item in subtractions:',
    '    plane = {"Z": "XY", "Y": "XZ", "X": "YZ"}.get(item["axis"], "XY")',
    '    center = view_centers.get(item["axis"]) or (0.0, 0.0)',
    '    points = [(float(x) - center[0], float(y) - center[1]) for x, y in item["profile"]]',
    '    cutter = cq.Workplane(plane).polyline(points).close().extrude(item["depth"])',
    '    _cb = cutter.val().BoundingBox()',
    '    if item["axis"] == "X":',
    '        cutter = cutter.translate(cq.Vector(-(_cb.xmin + _cb.xmax) / 2, 0, 0))',
    '    elif item["axis"] == "Y":',
    '        cutter = cutter.translate(cq.Vector(0, -(_cb.ymin + _cb.ymax) / 2, 0))',
    '    else:',
    '        cutter = cutter.translate(cq.Vector(0, 0, -(_cb.zmin + _cb.zmax) / 2))',
    '    result = result.cut(cutter)',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'assert _vol > 0, "visual hull 没有有效实体"',
    'print("HULL_CHECK", round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2), round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function buildMultiProfileScript(params) {
  const base = params && params.base && Array.isArray(params.base.profile) ? params.base : null
  if (!base || base.profile.length < 3) return ''
  const adds = Array.isArray(params.add) ? params.add : []
  const subs = Array.isArray(params.subtract) ? params.subtract : []
  const density = numberParam(params, 'density', 2.7)
  const baseThickness = numberParam(base, 'thickness', 2)
  return [
    'import cadquery as cq',
    '',
    '# multi-contour part: base extrusion + additive features - subtractive features',
    'base = ' + JSON.stringify({ profile: base.profile, thickness: baseThickness }),
    'adds = ' + JSON.stringify(adds.map((item) => ({ profile: item.profile || [], thickness: numberParam(item, 'thickness', 2), z: Number(item.z) || 0 }))),
    'subs = ' + JSON.stringify(subs.map((item) => ({ profile: item.profile || [], thickness: numberParam(item, 'thickness', 5), z: Number(item.z) || -0.1 }))),
    'density = ' + density,
    'result = cq.Workplane("XY").polyline([(float(x), float(y)) for x, y in base["profile"]]).close().extrude(base["thickness"])',
    'for feature in adds:',
    '    if len(feature["profile"]) < 3:',
    '        continue',
    '    shape = cq.Workplane("XY").polyline([(float(x), float(y)) for x, y in feature["profile"]]).close().extrude(feature["thickness"]).translate((0, 0, feature["z"]))',
    '    result = result.union(shape)',
    'for feature in subs:',
    '    if len(feature["profile"]) < 3:',
    '        continue',
    '    shape = cq.Workplane("XY").polyline([(float(x), float(y)) for x, y in feature["profile"]]).close().extrude(feature["thickness"] + 0.2).translate((0, 0, feature["z"] - 0.1))',
    '    result = result.cut(shape)',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'assert _vol > 0, "多轮廓布尔未生成有效实体"',
    'print("MULTI_CHECK", round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2), round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function buildRevolveProfileScript(params) {
  const points = Array.isArray(params && params.profile) ? params.profile : []
  if (points.length < 3) return ''
  const angle = numberParam(params, 'angle', 360)
  const density = numberParam(params, 'density', 2.7)
  return [
    'import cadquery as cq',
    '',
    '# generic revolved part: profile points are (radius, z) in the XZ plane',
    'profile = ' + JSON.stringify(points),
    'angle = ' + angle,
    'density = ' + density,
    'wp = cq.Workplane("XZ").polyline([(float(r), float(z)) for r, z in profile]).close()',
    'result = wp.revolve(angle, (0, 0, 0), (0, 1, 0))',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'assert _vol > 0, "回转体未生成有效实体"',
    'print("PROFILE_CHECK", round(_bb.xlen, 2), round(_bb.ylen, 2), round(_bb.zlen, 2), round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function buildFlatPlateScript(params) {
  const width = numberParam(params, 'width', 54)
  const height = numberParam(params, 'height', 25)
  const thickness = numberParam(params, 'thickness', 1.2)
  const radius = numberParam(params, 'cornerRadius', 0)
  const density = numberParam(params, 'density', 2.7)
  const holes = Array.isArray(params && params.holes) ? params.holes : []
  const slots = Array.isArray(params && params.slots) ? params.slots : []
  const holeLines = holes.map((hole) => '    (' + Number(hole.x || 0) + ', ' + Number(hole.y || 0) + ', ' + Number(hole.diameter || 3) + '),')
  const slotLines = slots.map((slot) => '    (' + Number(slot.x || 0) + ', ' + Number(slot.y || 0) + ', ' + Number(slot.length || 10) + ', ' + Number(slot.width || 2) + ', ' + Number(slot.angle || 0) + '),')
  return [
    'import cadquery as cq',
    '',
    '# flat plate / bent-part blank / gasket with optional corner radius, holes, slots',
    'width = ' + width,
    'height = ' + height,
    'thickness = ' + thickness,
    'corner_r = ' + radius,
    'density = ' + density,
    'outer_slot_len = ' + (Number(params && params.outerSlot && params.outerSlot.length) || 0),
    'outer_slot_w = ' + (Number(params && params.outerSlot && params.outerSlot.width) || 0),
    'if outer_slot_len > 0 and outer_slot_w > 0:',
    '    result = cq.Workplane("XY").slot2D(outer_slot_len, outer_slot_w).extrude(thickness)',
    'else:',
    '    result = cq.Workplane("XY").rect(width, height).extrude(thickness)',
    '    if corner_r > 0:',
    '        result = result.edges("|Z").fillet(corner_r)',
    'holes = [',
    ...holeLines,
    ']',
    'if holes:',
    '    result = result.faces(">Z").workplane().pushPoints([(x, y) for x, y, _d in holes]).hole(min(d for _x, _y, d in holes))',
    'slots = [',
    ...slotLines,
    ']',
    'for x, y, slen, swid, angle in slots:',
    '    cutter = cq.Workplane("XY").center(x, y).slot2D(slen, swid, angle).extrude(thickness + 2).translate((0, 0, -1))',
    '    result = result.cut(cutter)',
    '_bb = result.val().BoundingBox()',
    '_vol = result.val().Volume()',
    '_mass = _vol * density / 1000.0',
    'expected_w = outer_slot_len if outer_slot_len > 0 else width',
    'expected_h = outer_slot_w if outer_slot_len > 0 else height',
    'assert abs(_bb.xlen - expected_w) < 0.8, "bbox.xlen %.2f" % _bb.xlen',
    'assert abs(_bb.ylen - expected_h) < 0.8, "bbox.ylen %.2f" % _bb.ylen',
    'assert abs(_bb.zlen - thickness) < 0.3, "bbox.zlen %.2f" % _bb.zlen',
    'print("PART_CHECK", _bb.xlen, _bb.ylen, _bb.zlen, round(_vol, 2), round(_mass, 2))',
  ].join('\n')
}

function partTemplateScript(template, params) {
  if (template === 'bent_plate') return buildBentPlateScript(params || {})
  if (template === 'rect_tube') return buildRectTubeScript(params || {})
  if (template === 'flat_plate') return buildFlatPlateScript(params || {})
  if (template === 'extrude_profile') return buildExtrudeProfileScript(params || {})
  if (template === 'revolve_profile') return buildRevolveProfileScript(params || {})
  if (template === 'multi_profile') return buildMultiProfileScript(params || {})
  if (template === 'visual_hull') return buildVisualHullScript(params || {})
  return ''
}

function expectedMass(template, params) {
  const p = params || {}
  if (template === 'bent_plate') {
    const width = numberParam(p, 'width', 30), height = numberParam(p, 'height', 40.8)
    const thickness = numberParam(p, 'thickness', 2), flange = numberParam(p, 'flange', 6)
    const density = numberParam(p, 'density', 2.73)
    const area = thickness * height + (flange - thickness) * thickness
    return area * width * density / 1000
  }
  if (template === 'rect_tube') {
    const width = numberParam(p, 'width', 20.5), height = numberParam(p, 'height', 18.55)
    const length = numberParam(p, 'length', 238), wall = numberParam(p, 'wall', 1.15)
    const density = numberParam(p, 'density', 2.68)
    const area = width * height - (width - 2 * wall) * (height - 2 * wall)
    let volume = area * length
    const slots = p && typeof p.slots === 'object' && p.slots !== null ? p.slots : null
    if (slots) {
      const count = Math.max(0, Math.round(numberParam(slots, 'count', 36)))
      volume -= count * numberParam(slots, 'length', 12) * numberParam(slots, 'width', 3.2) * wall
    }
    const holes = p && typeof p.holes === 'object' && p.holes !== null ? p.holes : null
    if (holes) {
      const count = Math.max(0, Math.round(numberParam(holes, 'count', 16)))
      const d = numberParam(holes, 'diameter', 3)
      volume -= count * Math.PI * (d / 2) ** 2 * wall
    }
    return volume * density / 1000
  }
  if (template === 'flat_plate') {
    const width = numberParam(p, 'width', 54), height = numberParam(p, 'height', 25)
    const thickness = numberParam(p, 'thickness', 1.2), density = numberParam(p, 'density', 2.7)
    let area = width * height
    if (p.outerSlot && Number(p.outerSlot.length) > 0 && Number(p.outerSlot.width) > 0) {
      const sl = Number(p.outerSlot.length), sw = Number(p.outerSlot.width)
      area = (sl - sw) * sw + Math.PI * (sw / 2) ** 2
    }
    for (const hole of Array.isArray(p.holes) ? p.holes : []) area -= Math.PI * (Number(hole.diameter || 3) / 2) ** 2
    for (const slot of Array.isArray(p.slots) ? p.slots : []) area -= Number(slot.length || 0) * Number(slot.width || 0)
    return area * thickness * density / 1000
  }
  return null
}



export { numberParam }
export { buildBentPlateScript }
export { buildRectTubeScript }
export { buildExtrudeProfileScript }
export { buildVisualHullScript }
export { buildMultiProfileScript }
export { buildRevolveProfileScript }
export { buildFlatPlateScript }
export { partTemplateScript }
export { expectedMass }
