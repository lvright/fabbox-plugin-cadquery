"""
截面多边形 × 长度 -> 薄壁 BRep（C/L/U/Z 折弯件），并切孔/开口。

实现用 几何内核（OpenCASCADE）直接建模，不经过 CadQuery：
- 截面多边形（YZ 平面，u->Z, v->Y）沿 X 拉伸 -> 主实体；
- 主视图内环 -> 沿 Z 的棱柱刀（贯穿腹板）；
- 主视图圆孔 -> 沿 Z 的圆柱刀；
- 翼缘孔 -> 沿 Y 的圆柱刀（阶梯孔：外圆沉孔 + 内圆贯穿）；
- 所有刀合成一个 compound，一次布尔剪切
"""
from __future__ import annotations

import math
import os

import numpy as np


# 几何内核 基础

def occ_imports():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepBuilderAPI import (BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon,
                                    BRepBuilderAPI_MakeEdge)
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.Bnd import Bnd_Box
    from OCP.GProp import GProp_GProps
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs
    from OCP.StlAPI import StlAPI_Writer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS, TopoDS_Compound
    from OCP.BRep import BRep_Builder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    return locals()


def polygon_face(points3d, occ):
    """
    由 3D 点列（共面、有序、不闭合重复）构造平面 face
    """
    builder = occ['BRepBuilderAPI_MakePolygon']()
    for x, y, z in points3d:
        builder.Add(occ['gp_Pnt'](float(x), float(y), float(z)))
    builder.Close()
    if not builder.IsDone():
        raise RuntimeError('截面/开口多边形构造失败（点列退化）')
    wire = builder.Wire()
    face_builder = occ['BRepBuilderAPI_MakeFace'](wire)
    if not face_builder.IsDone():
        raise RuntimeError('截面/开口平面构造失败（点列不共面或不闭合）')
    return face_builder.Face()


def extrude_face(face, vector, occ):
    prism = occ['BRepPrimAPI_MakePrism'](face, occ['gp_Vec'](*vector))
    return prism.Shape()


def cylinder(origin, direction, radius, height, occ):
    axis = occ['gp_Ax2'](occ['gp_Pnt'](*origin), occ['gp_Dir'](*direction))
    return occ['BRepPrimAPI_MakeCylinder'](axis, float(radius), float(height)).Shape()


def compoundValue(shapes, occ):
    builder = occ['BRep_Builder']()
    compound = occ['TopoDS_Compound']()
    builder.MakeCompound(compound)
    for shape in shapes:
        builder.Add(compound, shape)
    return compound


def bbox_of_shape(shape, occ=None):
    if occ is None:
        occ = occ_imports()
    box = occ['Bnd_Box']()
    occ['BRepBndLib'].Add_s(shape, box, False)
    if box.IsVoid():
        return None
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return [float(xmax - xmin), float(ymax - ymin), float(zmax - zmin)], [float(xmin), float(ymin), float(zmin)]


def volume_of_shape(shape, occ=None):
    if occ is None:
        occ = occ_imports()
    props = occ['GProp_GProps']()
    occ['BRepGProp'].VolumeProperties_s(shape, props)
    return float(props.Mass())


def solid_count(shape, occ=None):
    if occ is None:
        occ = occ_imports()
    explorer = occ['TopExp_Explorer'](shape, occ['TopAbs_SOLID'])
    count = 0
    while explorer.More():
        count += 1
        explorer.Next()
    return count


def is_valid(shape, occ=None):
    if occ is None:
        occ = occ_imports()
    return bool(occ['BRepCheck_Analyzer'](shape).IsValid())


def count_cylindrical_faces(shape, occ=None):
    """
    统计圆柱面数量（用于孔径自检）
    """
    if occ is None:
        occ = occ_imports()
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    radii = []
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        face = TopoDS.Face_s(explorer.Current())
        try:
            surface = BRepAdaptor_Surface(face)
            if surface.GetType() == GeomAbs_Cylinder:
                radii.append(round(surface.Cylinder().Radius(), 3))
        except Exception:  # noqa: BLE001
            pass
        explorer.Next()
    return sorted(radii)


# 建模

def build_part(profile, length, holes, out_dir=None, export=True):
    """
    profile: {'profile2d': {'points': [[u,v],...]}}（u->Z, v->Y）。

    holes: holes_map.py 的输出（features）。
    返回 {'shape': TopoDS_Shape, 'stats': {...}, 'cutCount': int}
    """
    occ = occ_imports()
    points = profile['profile2d']['points']
    if len(points) < 3:
        raise RuntimeError('截面多边形点太少（%d），无法拉伸' % len(points))
    # 统一为逆时针（YZ 平面：X=0）
    area2d = 0.0
    for (u0, v0), (u1, v1) in zip(points, points[1:] + points[:1]):
        area2d += u0 * v1 - u1 * v0
    ordered = list(points) if area2d > 0 else list(reversed(points))
    profile_face = polygon_face([(0.0, float(v), float(u)) for u, v in ordered], occ)
    solid = extrude_face(profile_face, (float(length), 0.0, 0.0), occ)
    z_values = [float(u) for u, _ in ordered]
    y_values = [float(v) for _, v in ordered]
    depth = max(z_values)
    height = max(y_values)
    thickness = float(profile.get('thicknessMm') or 1.0)

    cutters = []
    cut_specs = []
    # 腹板开口（沿 Z 贯穿）
    for opening in holes['features']['webOpenings']:
        points2d = opening['pointsMm']
        if len(points2d) < 3:
            continue
        # 开口多边形方向统一
        area = 0.0
        for (x0, y0), (x1, y1) in zip(points2d, points2d[1:] + points2d[:1]):
            area += x0 * y1 - x1 * y0
        ordered2d = points2d if area > 0 else list(reversed(points2d))
        face = polygon_face([(float(x), float(y), -1.0) for x, y in ordered2d], occ)
        cutters.append(extrude_face(face, (0.0, 0.0, depth + 2.0), occ))
        cut_specs.append({'kind': 'web-opening',
                          'areaMm2': round(abs(area) / 2.0, 3),
                          'bboxMm': opening.get('bboxMm')})
    # 腹板圆孔（沿 Z 贯穿）
    for hole in holes['features']['webHoles']:
        radius = hole['diameterMm'] / 2.0
        cutters.append(cylinder((hole['xMm'], hole['yMm'], -1.0), (0.0, 0.0, 1.0),
                                 radius, depth + 2.0, occ))
        cut_specs.append({'kind': 'web-hole', 'diameterMm': hole['diameterMm'],
                          'centerMm': [hole['xMm'], hole['yMm']]})
    # 翼缘孔（沿 Y）
    for flange_key, holes_list in holes['features']['flangeHoles'].items():
        top_side = flange_key == 'top'
        for hole in holes_list:
            x, z = hole['xMm'], hole['depthMm']
            outer_radius = hole['outerRadiusMm']
            if hole['type'] == 'counterbore':
                inner_radius = hole['throughDiameterMm'] / 2.0
                cutters.append(cylinder((x, -1.0, z), (0.0, 1.0, 0.0),
                                         inner_radius, height + 2.0, occ))
                depth_cb = hole.get('counterboreDepthMm') or thickness * 0.5
                if top_side:
                    start_y = height + 0.5
                    direction = (0.0, -1.0, 0.0)
                else:
                    start_y = -0.5
                    direction = (0.0, 1.0, 0.0)
                cutters.append(cylinder((x, start_y, z), direction,
                                         outer_radius, depth_cb + 0.5, occ))
            else:
                cutters.append(cylinder((x, -1.0, z), (0.0, 1.0, 0.0),
                                         outer_radius, height + 2.0, occ))
            cut_specs.append({'kind': 'flange-hole', 'flange': flange_key,
                              'type': hole['type'], 'xMm': x, 'zMm': round(z, 4),
                              'outerDiameterMm': hole['outerDiameterMm'],
                              'throughDiameterMm': hole.get('throughDiameterMm')})
    if cutters:
        cutter_compound = compoundValue(cutters, occ)
        cut = occ['BRepAlgoAPI_Cut'](solid, cutter_compound)
        cut.Build()
        if not cut.IsDone():
            raise RuntimeError('布尔剪切失败（孔/开口刀具与实体运算失败）')
        solid = cut.Shape()
    stats = {
        'bboxMm': None,
        'volumeMm3': round(volume_of_shape(solid, occ), 3),
        'solidCount': solid_count(solid, occ),
        'valid': is_valid(solid, occ),
        'cylindricalRadii': count_cylindrical_faces(solid, occ),
        'profileAreaMm2': round(abs(area2d) / 2.0, 3),
        'lengthMm': round(float(length), 4),
        'profileBboxMm': [round(depth, 4), round(height, 4)],
    }
    box = bbox_of_shape(solid, occ)
    if box:
        stats['bboxMm'] = [round(value, 4) for value in box[0]]
        stats['bboxMinMm'] = [round(value, 4) for value in box[1]]
    result = {'ok': True, 'shape': solid, 'stats': stats,
              'cutSpecs': cut_specs, 'cutCount': len(cut_specs)}
    if export and out_dir:
        result.update(export_shapes(solid, out_dir, occ))
    return result


def export_shapes(shape, out_dir, occ=None):
    if occ is None:
        occ = occ_imports()
    os.makedirs(out_dir, exist_ok=True)
    step_path = os.path.join(out_dir, 'part.step')
    stl_path = os.path.join(out_dir, 'part.stl')
    writer = occ['STEPControl_Writer']()
    status = writer.Transfer(shape, occ['STEPControl_AsIs'])
    writer.Write(step_path)
    mesh = occ['BRepMesh_IncrementalMesh'](shape, 0.1, False, 0.2, True)
    mesh.Perform()
    stl_writer = occ['StlAPI_Writer']()
    stl_writer.ASCIIMode = False
    stl_writer.Write(shape, stl_path)
    return {'stepPath': os.path.abspath(step_path), 'stlPath': os.path.abspath(stl_path)}


def main(argv=None):
    import argparse
    import json
    parser = argparse.ArgumentParser(description='截面 + 孔 -> BRep/STEP/STL')
    parser.add_argument('--profile', required=True)
    parser.add_argument('--holes', required=True)
    parser.add_argument('--length', type=float, default=None, help='长度（默认取主视图宽度，写在 views.json 里）')
    parser.add_argument('--outdir', required=True)
    args = parser.parse_args(argv)
    try:
        with open(args.profile, 'r', encoding='utf-8') as handle:
            profile = json.load(handle)
        with open(args.holes, 'r', encoding='utf-8') as handle:
            holes = json.load(handle)
        length = args.length
        if length is None:
            length = holes.get('lengthMm')
        if length is None:
            raise RuntimeError('没有长度（--length 或 holes.json 的 lengthMm）')
        result = build_part(profile, length, holes, args.outdir, export=True)
    except Exception as error:  # noqa: BLE001
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False))
        return 1
    payload = {'ok': True, 'stats': result['stats'], 'cutCount': result['cutCount'],
               'stepPath': result.get('stepPath'), 'stlPath': result.get('stlPath')}
    print('SHEETMETAL_BUILD ' + json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(main())
